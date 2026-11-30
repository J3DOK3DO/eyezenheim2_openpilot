"""Stop-line assist: the horizon stop (a red light the model's 10 s plan doesn't reach yet)."""
from types import SimpleNamespace

import numpy as np

import openpilot.selfdrive.controls.lib.stop_line_assist as sla

T = np.linspace(0.0, 10.0, 33)


def braking_plan(v0: float, a: float, v_floor: float):
  """Plan braking at a constant a from v0, flattening at v_floor (a stop the horizon doesn't reach if v_floor > 0)."""
  v = np.maximum(v0 - a * T, v_floor)
  x = np.concatenate([[0.0], np.cumsum(np.diff(T) * (v[1:] + v[:-1]) / 2)])
  return v, x


def test_horizon_stop_found_and_errs_short():
  v_cut, x_cut = braking_plan(16.0, 1.45, 0.0)
  # same braking, but the plan only shows the first 9.5 s: it ends at ~2.2 m/s
  keep = T <= 9.5
  stop = sla.StopLineAssist._horizon_stop_x(16.0, v_cut[keep], x_cut[keep], T[keep])
  true_stop = 16.0 ** 2 / (2 * 1.45)
  assert stop is not None
  assert x_cut[keep][-1] < stop <= true_stop + 0.5


def test_no_horizon_stop_when_still_fast_or_flat():
  v, x = braking_plan(16.0, 0.6, 0.0)  # ends at 10 m/s: too fast to call it a stop
  assert sla.StopLineAssist._horizon_stop_x(16.0, v, x, T) is None
  v, x = braking_plan(16.0, 3.0, 3.0)  # slows to a steady 3 m/s (a turn): not decelerating at the end
  assert sla.StopLineAssist._horizon_stop_x(16.0, v, x, T) is None


def test_no_horizon_stop_for_rolling_stop():
  v = np.concatenate([np.linspace(10.0, 2.0, 20), np.linspace(2.0, 6.0, 13)])  # slows, then speeds up again
  x = np.concatenate([[0.0], np.cumsum(np.diff(T) * (v[1:] + v[:-1]) / 2)])
  assert sla.StopLineAssist._horizon_stop_x(10.0, v, x, T) is None


def test_assist_brakes_for_horizon_stop(monkeypatch):
  monkeypatch.setattr(sla, "Params", lambda: SimpleNamespace(get_bool=lambda k: k == "StopLineAssist"))
  keep = T <= 9.5
  v, x = braking_plan(16.0, 1.45, 0.0)
  model = SimpleNamespace(velocity=SimpleNamespace(x=list(v[keep]), t=list(T[keep])), position=SimpleNamespace(x=list(x[keep])))
  sm = {
    'modelV2': model,
    'radarState': SimpleNamespace(leadOne=SimpleNamespace(present=False, dRel=0.0)),
    'selfdriveState': SimpleNamespace(experimentalMode=True, enabled=True),
    'carState': SimpleNamespace(gasPressed=False),
  }
  a = sla.StopLineAssist(0.05)
  out = 0.0
  for _ in range(40):
    out = a.update(sm, 16.0, -0.6)
  assert a.active and out < -1.0  # firmer than the model's -0.6, steady rather than late

  sm['radarState'] = SimpleNamespace(leadOne=SimpleNamespace(present=True, dRel=40.0))  # a car stopped before the line
  a = sla.StopLineAssist(0.05)
  for _ in range(40):
    out = a.update(sm, 16.0, -0.6)
  assert not a.active and out == -0.6


def test_wet_roads_brakes_earlier_and_gentler(monkeypatch):
  keep = T <= 9.5
  v = np.where(T < 3.0, 16.0, np.maximum(16.0 - 2.0 * (T - 3.0), 0.0))  # cruise 3 s, then the model brakes late and hard
  x = np.concatenate([[0.0], np.cumsum(np.diff(T) * (v[1:] + v[:-1]) / 2)])
  model = SimpleNamespace(velocity=SimpleNamespace(x=list(v[keep]), t=list(T[keep])), position=SimpleNamespace(x=list(x[keep])))
  sm = {
    'modelV2': model,
    'radarState': SimpleNamespace(leadOne=SimpleNamespace(present=False, dRel=0.0)),
    'selfdriveState': SimpleNamespace(experimentalMode=True, enabled=True),
    'carState': SimpleNamespace(gasPressed=False),
  }
  outs = {}
  for wet in (False, True):
    monkeypatch.setattr(sla, "Params", lambda wet=wet: SimpleNamespace(get_bool=lambda k: k == "StopLineAssist" or (wet and k in ("WetRoads", "WetRoadsAuto"))))
    a = sla.StopLineAssist(0.05)
    for _ in range(60):
      outs[wet] = a.update(sm, 16.0, -0.3)
  assert outs[True] >= -sla.WET_LIGHT_COMFORT_DECEL - 1e-6  # capped gentler when wet
  assert outs[False] < outs[True]

  # a stop past the horizon that's still too far out to count when dry (ends at 7 m/s, 44% of our speed) counts when wet
  v7, x7 = braking_plan(16.0, 0.9, 0.0)
  assert sla.StopLineAssist._horizon_stop_x(16.0, v7, x7, T) is None
  assert sla.StopLineAssist._horizon_stop_x(16.0, v7, x7, T, sla.WET_HORIZON_STOP_V, sla.WET_HORIZON_STOP_RATIO) is not None


def test_horizon_stop_coming_in_fast():
  v, x = braking_plan(24.0, 1.5, 0.0)  # ~54 mph, the plan ends at 9 m/s: well above walking pace, but braking firmly
  stop = sla.StopLineAssist._horizon_stop_x(24.0, v, x, T)
  assert stop is not None and x[-1] < stop <= 24.0 ** 2 / (2 * 1.5) + 0.5  # never past where the plan would stop
  v, x = braking_plan(24.0, 0.3, 0.0)  # easing off a little: not a stop
  assert sla.StopLineAssist._horizon_stop_x(24.0, v, x, T) is None
