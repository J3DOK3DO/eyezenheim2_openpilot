"""When the recorder resets the cameras (blindspotd.py: every camera stuck, so the hub is reconnected, or one camera
stuck, so the recorder restarts), it leaves a note here. The driving screen shows "Cameras resetting…" until every
camera's picture is back, then "Cameras back" for a moment, and the narrator says both, so orange camera letters
during a reset don't look like a failure. Times are CLOCK_MONOTONIC, shared by all processes.
"""
import json
import os
import time

RESET_PATH = '/dev/shm/blindspot_reset.json'
RESETTING_MAX_S = 60.0  # no pictures this long after a reset: stop saying "resetting" (the usual "no video" shows)
SETTLE_S = 2.0  # the cameras are only closed a moment after the note: "back" counts from this long after it
BACK_SHOW_S = 4.0
RESETTING_TEXT = "Cameras resetting…"
BACK_TEXT = "Cameras back"


def note_reset(why: str, path: str = RESET_PATH, now: float | None = None) -> None:
  try:
    tmp = f"{path}.tmp"
    with open(tmp, 'w') as f:
      json.dump({'time': time.monotonic() if now is None else now, 'why': why}, f)
    os.replace(tmp, path)
  except OSError:
    pass


def read_reset(path: str = RESET_PATH) -> float | None:
  try:
    with open(path) as f:
      return float(json.load(f)['time'])
  except (OSError, ValueError, KeyError, TypeError):
    return None


class ResetWatch:
  """Turns the reset note and whether every camera has a picture into 'resetting' / 'back' (once each per reset)."""

  def __init__(self):
    self.seen: float | None = None  # the reset note already acted on
    self.resetting_since: float | None = None
    self.back_at: float | None = None

  def update(self, reset_t: float | None, all_working: bool, now: float) -> str | None:
    if reset_t is not None and reset_t != self.seen and 0 <= now - reset_t < RESETTING_MAX_S:
      self.seen, self.resetting_since, self.back_at = reset_t, reset_t, None
      return 'resetting'
    if self.resetting_since is not None:
      if all_working and now - self.resetting_since >= SETTLE_S:
        self.resetting_since, self.back_at = None, now
        return 'back'
      if now - self.resetting_since >= RESETTING_MAX_S:
        self.resetting_since = None
    return None

  def message(self, now: float) -> str | None:
    if self.resetting_since is not None:
      return RESETTING_TEXT
    if self.back_at is not None and now - self.back_at < BACK_SHOW_S:
      return BACK_TEXT
    return None
