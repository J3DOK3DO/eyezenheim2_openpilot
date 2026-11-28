"""Turn slowdown: ease the car down to a turn speed when a blinker is on (right and left, separate toggles).

The model doesn't know you're about to turn: at a green light with a blinker on it carries the full road speed
into the intersection. A driver lifts off and slows smoothly as they signal; this does the same.
On a left turn it only sets the speed: yielding to oncoming traffic is still up to the driver / model / radar.

  - one blinker on (not hazards) for BLINKER_HOLD, engaged with openpilot longitudinal, at or below START_MAX_SPEED
  - the car eases toward TURN_SPEED: the speed gap closes with time constant TAU, so braking starts gently, peaks at
    no more than A_MIN and fades out as the car reaches turn speed (no jab at the end)
  - braking firms up at no more than JERK and lets go at no more than RELEASE_JERK
  - below turn speed it only caps acceleration (e.g. launching from a red light into the turn), never brakes

It is one more candidate in the planner's min(), so it never adds throttle and never overrides a stop for a red light,
a stop line or a car ahead: whichever asks for less acceleration wins.

Cancelled until the blinker goes off by: gas, a lane change starting (blinker used to change lanes, not to turn),
disengaging. When the blinker turns off (after the turn it self-cancels) the cap is released smoothly.
Any internal error disables it for the drive.
"""
import numpy as np

from openpilot.cereal import log
from openpilot.common.constants import CV
from openpilot.common.params import Params
from openpilot.common.swaglog import cloudlog

LaneChangeState = log.LaneChangeState

PARAMS = {"right": "RightTurnSlowdown", "left": "LeftTurnSlowdown"}
TURN_SPEED = 12 * CV.MPH_TO_MS  # speed to take the turn at; under LaneTurnValue (19 mph) so Lane Turn Desire can steer it
START_MAX_SPEED = 45 * CV.MPH_TO_MS  # never arms above this (freeway exits / lane changes at speed)
BLINKER_HOLD = 0.6  # s a blinker must be on before anything happens (an accidental flick does nothing)
BLINKER_OFF_HOLD = 0.5  # s off before the blinker counts as off (rides over any flicker in the signal)
TAU = 1.6  # s: the gap to turn speed closes with this time constant -> braking tapers off as the car gets there
A_MIN = -1.8  # m/s2: firmest it brakes (a normal driver's slow-for-a-turn; 35 -> 13 mph in ~300 ft)
A_CAP_MAX = 2.0  # m/s2: loosest acceleration cap below turn speed
JERK = 0.9  # m/s3: how fast braking may firm up (very soft onset)
RELEASE_JERK = 1.0  # m/s3: how fast the cap lets go when the blinker turns off
CANCEL_LANE_CHANGE = (LaneChangeState.laneChangeStarting, LaneChangeState.laneChangeFinishing)


class TurnSlowdown:
  def __init__(self, dt: float):
    self.dt = dt
    self.params = Params()
    self.enabled = {side: self.params.get_bool(key) for side, key in PARAMS.items()}
    self.counter = 0
    self.failed = False

    self.side: str | None = None  # side whose blinker is on (raw), "right" / "left"
    self.on_t = 0.0  # s that blinker has been on
    self.off_t = 0.0  # s it has been off
    self.blinker: str | None = None  # debounced blinker side
    self.armed = False  # slowing for this blinker
    self.cancelled = False  # gas / lane change / too fast at arming: do nothing until the blinker goes off
    self.active = False  # a cap is being output (armed, or releasing)
    self.cmd = 0.0

  def _blinker(self, cs) -> str | None:
    side = "right" if cs.rightBlinker and not cs.leftBlinker else "left" if cs.leftBlinker and not cs.rightBlinker else None
    if side is not None and side != self.side:  # new blinker, or switched sides: start over
      self.side, self.on_t, self.blinker = side, 0.0, None
    if side is not None:
      self.on_t += self.dt
      self.off_t = 0.0
    else:
      self.off_t += self.dt
      if self.off_t >= BLINKER_OFF_HOLD:
        self.side, self.on_t = None, 0.0
    if self.blinker is None and self.side is not None and self.on_t >= BLINKER_HOLD:
      self.blinker = self.side
    elif self.blinker is not None and self.side is None:
      self.blinker = None
    return self.blinker

  def _target(self, sm, v_ego: float) -> float | None:
    cs = sm['carState']
    blinker = self._blinker(cs)
    if blinker is None or not self.enabled[blinker]:
      self.armed = self.cancelled = False
      return None
    if not sm['selfdriveState'].enabled or cs.gasPressed or sm['modelV2'].meta.laneChangeState in CANCEL_LANE_CHANGE:
      self.armed, self.cancelled = False, True
    if self.cancelled:
      return None
    if not self.armed:
      if v_ego > START_MAX_SPEED:
        self.cancelled = True  # signalled at freeway speed: leave it alone for this blinker
        return None
      self.armed = True
    return float(np.clip((TURN_SPEED - v_ego) / TAU, A_MIN, A_CAP_MAX))

  def update(self, sm, v_ego: float, a_ref: float) -> float | None:
    """Acceleration cap for the planner's min(), or None. a_ref is what the planner would otherwise do (so the cap
    starts from there instead of stepping)."""
    if self.counter % 50 == 0:
      self.enabled = {side: self.params.get_bool(key) for side, key in PARAMS.items()}
    self.counter += 1

    target = None
    if not self.failed:
      try:
        target = self._target(sm, v_ego)
      except Exception:
        cloudlog.exception("turn_slowdown: disabled after an error")
        self.failed = True
        self.armed = False

    if target is not None:
      if not self.active:
        self.active, self.cmd = True, a_ref
      self.cmd = float(np.clip(target, self.cmd - JERK * self.dt, self.cmd + RELEASE_JERK * self.dt))
    elif self.active:
      self.cmd += RELEASE_JERK * self.dt
      if self.cmd >= a_ref:
        self.active = False

    return self.cmd if self.active else None
