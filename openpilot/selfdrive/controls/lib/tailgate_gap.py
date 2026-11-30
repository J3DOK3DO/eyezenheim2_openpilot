"""Tailgate gap: more room to the car ahead while someone is tailgating us.

With a car close behind, a hard stop risks getting rear-ended, so the time we need is in front: a bigger gap to the
lead means that when the lead slows suddenly we can slow gently and the tailgater has time to react too.

- The rear USB camera's detector (blindspot plan, stage 5) writes REAR_STATUS_PATH:
  {"time": <CLOCK_MONOTONIC s>, "tailgater": true/false}. Until it exists, or if it stops writing, there is no
  tailgater and nothing changes.
- While tailgated, the time gap to the lead grows by up to EXTRA_T_FOLLOW. It grows slowly (RAMP_UP) so the room is
  made by easing off the accelerator over ~10 s, never by braking in front of the tailgater. Our own cruise speed
  is unchanged; this only matters with a car ahead.
- After the tailgater is gone for HOLD seconds, the gap shrinks back slowly (RAMP_DOWN).
- Only adds caution: it never shortens the gap or limits braking.
"""
import json
import time

from openpilot.common.params import Params

REAR_STATUS_PATH = '/dev/shm/blindspot_rear.json'
EXTRA_T_FOLLOW = 0.5  # s added to the time gap (1.45 s -> 1.95 s: ~48 ft more at 65 mph)
RAMP_UP = 0.04  # s of gap per second: full extra gap in ~12 s, about -0.2 m/s^2 of easing off at highway speed
RAMP_DOWN = 0.02  # s of gap per second
HOLD = 8.0  # s to keep the extra gap after the tailgater is gone (they often drop back and close in again)
STALE = 1.5  # s: a status older than this means no detector running
READ_EVERY = 0.25  # s between status reads
PARAMS_EVERY = 2.0  # s between toggle reads


def read_tailgater(now: float, path: str = REAR_STATUS_PATH) -> bool:
  try:
    with open(path) as f:
      st = json.load(f)
    return bool(st.get('tailgater')) and now - float(st.get('time', 0)) < STALE
  except (OSError, ValueError, TypeError, AttributeError):
    return False


class TailgateGap:
  def __init__(self, dt: float, path: str = REAR_STATUS_PATH, params=None):
    self.dt = dt
    self.path = path
    self.params = params if params is not None else Params()
    self.enabled = self.params.get_bool("TailgateGap")
    self.extra = 0.0  # s added to the time gap right now
    self.tailgater = False
    self._last_seen = -1e9
    self._next_read = 0.0
    self._next_params = PARAMS_EVERY

  def update(self, now: float | None = None) -> float:
    """Call every planner cycle; returns the seconds to add to the time gap."""
    now = time.monotonic() if now is None else now
    if now >= self._next_params:
      self.enabled = self.params.get_bool("TailgateGap")
      self._next_params = now + PARAMS_EVERY
    if now >= self._next_read:
      self.tailgater = self.enabled and read_tailgater(now, self.path)
      self._next_read = now + READ_EVERY
    if self.tailgater:
      self._last_seen = now
    want = EXTRA_T_FOLLOW if (self.enabled and now - self._last_seen < HOLD) else 0.0
    if want > self.extra:
      self.extra = min(want, self.extra + RAMP_UP * self.dt)
    else:
      self.extra = max(want, self.extra - RAMP_DOWN * self.dt)
    return self.extra
