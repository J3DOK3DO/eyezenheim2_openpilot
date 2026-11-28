from types import SimpleNamespace

import numpy as np

from openpilot.cereal import log
from openpilot.common.constants import CV
from openpilot.selfdrive.controls.lib import turn_slowdown as ts

DT = 0.05
LCS = log.LaneChangeState


class FakeParams:
  def __init__(self, right=True, left=True):
    self.vals = {"RightTurnSlowdown": right, "LeftTurnSlowdown": left}

  def get_bool(self, key):
    return self.vals[key]


def make(right=True, left=True):
  ts.Params = lambda: FakeParams(right, left)
  return ts.TurnSlowdown(DT)


def sm(right=True, left=False, gas=False, enabled=True, lcs=LCS.off):
  return {
    'carState': SimpleNamespace(rightBlinker=right, leftBlinker=left, gasPressed=gas),
    'selfdriveState': SimpleNamespace(enabled=enabled),
    'modelV2': SimpleNamespace(meta=SimpleNamespace(laneChangeState=lcs)),
  }


def drive(t, v0, a_model=0.0, ctrl=None, **kw):
  """Closed loop: the car follows min(model, cap). Returns (ctrl, speeds, accels)."""
  ctrl = ctrl or make()
  v, vs, accs = v0, [], []
  for _ in range(round(t / DT)):
    cap = ctrl.update(sm(**kw), v, a_model)
    a = a_model if cap is None else min(a_model, cap)
    v = max(0.0, v + a * DT)
    vs.append(v)
    accs.append(a)
  return ctrl, np.array(vs), np.array(accs)


def test_slows_smoothly_to_turn_speed():
  _, vs, accs = drive(25.0, 35 * CV.MPH_TO_MS)
  assert abs(vs[-1] - ts.TURN_SPEED) < 0.3
  assert accs.min() >= ts.A_MIN - 1e-6  # gentle
  jerk = np.diff(accs) / DT
  assert jerk.min() >= -ts.JERK - 1e-6  # soft onset
  assert accs[-1] > -0.2  # braking has faded out on arrival, no jab


def test_nothing_without_blinker_or_when_off():
  _, vs, _ = drive(10.0, 15.0, right=False)
  assert vs[-1] == 15.0
  _, vs, _ = drive(10.0, 15.0, ctrl=make(right=False))
  assert vs[-1] == 15.0


def test_left_turn_slows_too():
  _, vs, accs = drive(25.0, 35 * CV.MPH_TO_MS, right=False, left=True)
  assert abs(vs[-1] - ts.TURN_SPEED) < 0.3
  assert accs.min() >= ts.A_MIN - 1e-6


def test_each_side_has_its_own_toggle():
  _, vs, _ = drive(10.0, 15.0, ctrl=make(left=False), right=False, left=True)
  assert vs[-1] == 15.0
  _, vs, _ = drive(10.0, 15.0, ctrl=make(left=False))  # right still works
  assert vs[-1] < 15.0


def test_hazards_do_nothing():
  _, vs, _ = drive(10.0, 15.0, right=True, left=True)
  assert vs[-1] == 15.0


def test_switching_sides_restarts_the_hold():
  ctrl, _, _ = drive(2.0, 15.0, lcs=LCS.laneChangeStarting)  # right: cancelled by a lane change
  _, vs, _ = drive(3.0, 15.0, ctrl=ctrl, right=False, left=True)  # now left: a fresh blinker, arms again
  assert vs[-1] < 15.0


def test_quick_flick_does_nothing():
  _, vs, _ = drive(0.4, 15.0)
  assert vs[-1] == 15.0


def test_not_armed_at_freeway_speed():
  _, vs, _ = drive(10.0, 65 * CV.MPH_TO_MS)
  assert vs[-1] == 65 * CV.MPH_TO_MS


def test_lane_change_cancels_and_releases():
  ctrl, vs, _ = drive(3.0, 15.0)
  assert vs[-1] < 15.0
  ctrl, vs2, accs = drive(3.0, vs[-1], ctrl=ctrl, lcs=LCS.laneChangeStarting)
  assert accs[-1] == 0.0  # released back to the model
  ctrl, vs3, _ = drive(3.0, vs2[-1], ctrl=ctrl)  # same blinker after the lane change: stays cancelled
  assert vs3[-1] == vs2[-1]


def test_gas_cancels_until_blinker_off():
  ctrl, _, _ = drive(2.0, 15.0)
  ctrl, _, _ = drive(0.1, 15.0, ctrl=ctrl, gas=True)
  ctrl, vs, accs = drive(3.0, 15.0, ctrl=ctrl)
  assert accs[-1] == 0.0
  ctrl, _, _ = drive(1.0, 15.0, ctrl=ctrl, right=False)  # blinker off, then on again: arms again
  _, vs, _ = drive(3.0, 15.0, ctrl=ctrl)
  assert vs[-1] < 15.0


def test_launch_into_turn_is_capped_not_braked():
  _, vs, accs = drive(15.0, 0.0, a_model=1.5)
  assert accs.max() > 0.5  # still pulls away
  assert vs.max() < ts.TURN_SPEED + 0.5  # and settles near turn speed instead of 25 mph


def test_releases_smoothly_after_the_turn():
  ctrl, vs, _ = drive(20.0, 15.0)
  ctrl, vs, accs = drive(5.0, vs[-1], a_model=1.0, ctrl=ctrl, right=False)
  assert accs[-1] == 1.0
  assert (np.diff(accs) / DT).max() <= ts.RELEASE_JERK + 1e-6


def test_never_brakes_harder_than_needed_for_a_red_light():
  # the planner takes min(); a stop for a red light (model braking harder) always wins
  _, _, accs = drive(5.0, 15.0, a_model=-2.0)
  assert np.allclose(accs, -2.0)
