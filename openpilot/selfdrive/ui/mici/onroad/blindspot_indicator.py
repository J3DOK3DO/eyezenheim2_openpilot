"""Small camera icon by the speedometer while the blind-spot camera test (selfdrive/blindspot/blindspotd.py, or
tools/blindspot/uvc_grab.py run by hand) is recording, and the camera's side view while the left blinker is on.

The grabber writes /dev/shm/blindspot_status.json every half second. The icon blinks red while video is coming in;
if the video stops (camera dropped off the bus, or the grabber died) it turns solid with a "no video" warning, so a
test drive isn't wasted. Nothing shows when no recording has run since boot, and a finished one shows a short
"saved" note.

Parked: after 2 s in park, blindspotd stops recording and the drive's last minutes are finished (dashcam.py, status in
/dev/shm/blindspot_stitch.json), since many commas lose power when the car turns off. The pill says "Saving video",
then "Video saved", or "Card safe to pull" once the USB card is unmounted.

Side view: blindspotd writes a small mirrored RGBA frame to /dev/shm (decoded there, so the UI only uploads
320x240 pixels a few times a second). BlindspotCamView: 0 off, 1 full screen while the left blinker is on,
2 always, small in the lower left. Either way it's drawn under the narrator captions and openpilot's alerts.
"""
import struct
import json
import os
import time

import numpy as np
import raylib_nb as rl

from openpilot.selfdrive.blindspot.resets import ResetWatch, read_reset, BACK_TEXT
from openpilot.system.ui.lib.application import FontWeight, gui_app
from openpilot.system.ui.lib.polygon import draw_polygon
from openpilot.system.ui.lib.text_measure import measure_text_cached

STATUS_PATH = '/dev/shm/blindspot_status.json'
SAVE_STATUS_PATH = '/dev/shm/blindspot_stitch.json'  # dashcam.STATUS_PATH
PREVIEW_PATH = '/dev/shm/blindspot_preview.rgba'  # the left camera (or the only one)
RIGHT_PREVIEW_PATH = '/dev/shm/blindspot_preview_right.rgba'  # the right camera, while signalling right
REAR_PREVIEW_PATH = '/dev/shm/blindspot_preview_rear.rgba'  # the rear camera, after flashing the high beams
PREVIEW_HEADER = struct.Struct('<HHI')  # width, height, frame counter
PREVIEW_STALE_S = 1.0  # no new preview frame for this long: don't show a frozen picture
INSET_SIZE = (120, 90)  # the small view on screen: clear of the speed above and the PRNDL and gauge row to the right
VIEW_PARAM_EVERY = 2.0
CHECK_EVERY = 0.5  # s between status reads
STALE_S = 3.0  # no status update for this long while recording: the grabber died
NO_VIDEO_S = 3.0  # no frame for this long: the camera stopped
DONE_SHOW_S = 8.0  # how long "saved" stays up after a recording ends
ICON_H = 22

OFF, RECORDING, NO_VIDEO, DONE, PARKED = 'off', 'recording', 'no_video', 'done', 'parked'
SAVE_HIDDEN, SAVING, SAVED, SAVE_FAILED = 'hidden', 'saving', 'saved', 'failed'
SAVE_STALE_S = 600.0  # dashcam.py writes when it starts and ends: the last minutes take up to a few minutes
SAVED_SHOW_S = 10.0
CARD_SHOW_S = 120.0
SAVE_FAILED_SHOW_S = 15.0
GREEN = rl.Color(80, 220, 120, 255)
RED = rl.Color(255, 50, 50, 255)
WARN = rl.Color(255, 176, 0, 255)


def classify_save(status: dict | None, now: float) -> tuple[str, str]:
  """(state, message) for saving the drive's video after parking, from dashcam.py's status."""
  if not status:
    return SAVE_HIDDEN, ""
  age = now - float(status.get('time', 0))
  state = status.get('state')
  if state == 'saving':
    return (SAVING, "Saving video") if age < SAVE_STALE_S else (SAVE_HIDDEN, "")
  if state == 'saved':
    if status.get('card_removable'):
      return (SAVED, "Card safe to pull") if age < CARD_SHOW_S else (SAVE_HIDDEN, "")
    return (SAVED, "Video saved") if age < SAVED_SHOW_S else (SAVE_HIDDEN, "")
  if state == 'failed':
    return (SAVE_FAILED, "Video kept in pieces") if age < SAVE_FAILED_SHOW_S else (SAVE_HIDDEN, "")
  return SAVE_HIDDEN, ""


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
  if state == 'parked':
    return PARKED, ""  # not recording while in park
  last = status.get('last_frame_age')
  if state == 'reconnecting' or last is None or last > NO_VIDEO_S:
    return NO_VIDEO, "Blind-spot cam: no video"
  return RECORDING, ""


CAM_LETTERS = (('front', 'F'), ('left', 'L'), ('right', 'R'), ('rear', 'B'))  # B: back, so it isn't confused with R


def camera_letters(status: dict | None) -> list[tuple[str, bool]]:
  """With several cameras: (letter, working) for each, in L R B order. Working: a picture in the last NO_VIDEO_S."""
  cams = (status or {}).get('cams')
  if not isinstance(cams, dict):
    return []
  out = []
  for role, letter in CAM_LETTERS:
    if role in cams:
      age = cams[role]
      out.append((letter, age is not None and float(age) <= NO_VIDEO_S))
  return out


def drops_label(status: dict | None) -> str | None:
  """How many times the cameras dropped out this drive ("3 drops"), None before the first."""
  try:
    n = int((status or {}).get('drops') or 0)
  except (TypeError, ValueError):
    return None
  return f"{n} drop{'s' if n != 1 else ''}" if n > 0 else None


def storage_tag(status: dict | None) -> tuple[str, bool] | None:
  """(text, warn) beside the icon: "SD" when recording to the card; "FULL" (warn) when the oldest recordings are
  being deleted to make room. None: internal storage with room to spare."""
  status = status or {}
  card, full = status.get('storage') == 'card', bool(status.get('full'))
  if card:
    return ("SD FULL", True) if full else ("SD", False)
  return ("FULL", True) if full else None


def camera_polygons(x: float, y: float, h: float) -> list[np.ndarray]:
  """Video camera: body and lens hood (triangle), top-left at (x, y), h tall. Screen coordinates."""
  body = np.array([(x, y + h * 0.15), (x + h * 0.95, y + h * 0.15), (x + h * 0.95, y + h * 0.85), (x, y + h * 0.85)])
  hood = np.array([(x + h * 1.0, y + h * 0.5), (x + h * 1.45, y + h * 0.18), (x + h * 1.45, y + h * 0.82)])
  return [body, hood]


class BlindspotIndicator:
  def __init__(self, preview_path: str = PREVIEW_PATH):
    self._preview_path = preview_path
    self._checked = 0.0
    self._status: dict | None = None
    self._save_status: dict | None = None
    self._mtime = 0.0
    self._view = 0
    self._view_checked = -VIEW_PARAM_EVERY
    self._tex: rl.Texture | None = None
    self._tex_size = (0, 0)
    self._preview_counter = -1
    self._preview_new_at = -1e9
    self._preview_checked = 0.0
    self._resets = ResetWatch()
    self._reset_checked = 0.0
    self._reset_t: float | None = None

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
        with open(self._preview_path, 'rb') as f:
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

  def render_view(self, content: rl.Rectangle, show: bool, full: bool = False) -> None:
    """The side camera's (mirrored) picture: small in the left of the camera view, or filling it (`full`)."""
    if not show or not self._update_preview():
      return
    if full:
      self._render_full(content)
      return
    w, h = INSET_SIZE  # fixed on screen, whatever the preview's resolution
    x, y = content.x + 8, content.y + content.height - h - 10
    rl.draw_rectangle_rec(rl.Rectangle(x - 3, y - 3, w + 6, h + 6), rl.Color(0, 0, 0, 200))
    rl.draw_texture_pro(self._tex, rl.Rectangle(0, 0, self._tex_size[0], self._tex_size[1]), rl.Rectangle(x, y, w, h),
                        rl.Vector2(0, 0), 0.0, rl.WHITE)
    rl.draw_rectangle_lines_ex(rl.Rectangle(x - 3, y - 3, w + 6, h + 6), 2, rl.Color(255, 176, 0, 230))

  def _render_full(self, content: rl.Rectangle) -> None:
    """Fill the camera view, keeping the picture's shape: scaled to cover, the overflow cropped evenly."""
    tw, th = self._tex_size
    scale = max(content.width / tw, content.height / th)
    sw, sh = content.width / scale, content.height / scale  # the part of the picture that fits
    src = rl.Rectangle((tw - sw) / 2, (th - sh) / 2, sw, sh)
    rl.draw_texture_pro(self._tex, src, content, rl.Vector2(0, 0), 0.0, rl.WHITE)
    rl.draw_rectangle_lines_ex(content, 4, rl.Color(255, 176, 0, 230))

  def _read(self) -> None:
    now = time.monotonic()
    if now - self._checked < CHECK_EVERY:
      return
    self._checked = now
    try:
      with open(SAVE_STATUS_PATH) as f:
        self._save_status = json.load(f)
    except (OSError, ValueError):
      self._save_status = None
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
    now = time.monotonic()  # CLOCK_MONOTONIC is shared by all processes
    state, message = classify(self._status, now)
    save, _ = classify_save(self._save_status, now)  # drawn by render_save, above the gear popup
    letters = camera_letters(self._status)
    all_working = state == RECORDING and all(w for _, w in letters)
    if now - self._reset_checked >= CHECK_EVERY:
      self._reset_checked, self._reset_t = now, read_reset()
    self._resets.update(self._reset_t, all_working, now)
    reset_message = self._resets.message(now)  # "Cameras resetting…" / "Cameras back": a reset, not a failure
    if state in (OFF, PARKED):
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
    tag_font = gui_app.font(FontWeight.BOLD)
    tx = x + ICON_H * 1.6
    if state != DONE:
      # several cameras: a letter each beside the icon, green while that camera's picture is coming in, orange if not
      for letter, working in camera_letters(self._status):
        rl.draw_text_ex(tag_font, letter, rl.Vector2(tx + 1, y + 1), 18, 0, rl.Color(0, 0, 0, 150))
        rl.draw_text_ex(tag_font, letter, rl.Vector2(tx, y), 18, 0, GREEN if working else WARN)
        tx += 16
    tag = storage_tag(self._status) if state != DONE else None
    if tag is not None:
      # "SD": recordings go to the USB card. "FULL" (amber): the oldest recordings are being deleted to make room
      text, warn = tag
      tx += 4
      rl.draw_text_ex(tag_font, text, rl.Vector2(tx + 1, y + 1), 18, 0, rl.Color(0, 0, 0, 150))
      rl.draw_text_ex(tag_font, text, rl.Vector2(tx, y), 18, 0, WARN if warn else rl.WHITE)
      tx += measure_text_cached(tag_font, text, 18).x
    drops = drops_label(self._status) if state != DONE else None
    if drops is not None:
      # how flaky the cameras are this drive, at a glance
      tx += 8
      rl.draw_text_ex(tag_font, drops, rl.Vector2(tx + 1, y + 1), 18, 0, rl.Color(0, 0, 0, 150))
      rl.draw_text_ex(tag_font, drops, rl.Vector2(tx, y), 18, 0, rl.Color(255, 255, 255, 200))

    if reset_message and save == SAVE_HIDDEN and state != DONE:
      self._draw_pill(content, reset_message, rl.Color(0, 90, 30, 215) if reset_message == BACK_TEXT else rl.Color(150, 90, 0, 225))
    elif message and save == SAVE_HIDDEN:
      self._draw_pill(content, message, rl.Color(0, 90, 30, 215) if state == DONE else rl.Color(150, 20, 20, 225))

  def render_save(self, content: rl.Rectangle) -> None:
    """After parking: "Saving video", then "Video saved" / "Card safe to pull". Drawn after the gear popup."""
    self._read()
    save, message = classify_save(self._save_status, time.monotonic())
    if save == SAVE_HIDDEN:
      return
    fill = {SAVING: rl.Color(40, 40, 40, 225), SAVED: rl.Color(0, 90, 30, 215)}.get(save, rl.Color(150, 90, 0, 225))
    self._draw_pill(content, message, fill)

  @staticmethod
  def _draw_pill(content: rl.Rectangle, message: str, fill: rl.Color) -> None:
    font = gui_app.font(FontWeight.SEMI_BOLD)
    size = 22
    ext = measure_text_cached(font, message, size, 0)
    w, h = ext.x + 28, ext.y + 10
    box = rl.Rectangle(content.x + (content.width - w) / 2, content.y + 70, w, h)
    rl.draw_rectangle_rounded(box, 0.5, 8, fill)
    rl.draw_text_ex(font, message, rl.Vector2(box.x + 14, box.y + 5), size, 0, rl.WHITE)
