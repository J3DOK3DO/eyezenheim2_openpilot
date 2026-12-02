from openpilot.selfdrive.controls.lib import habit_recorder as hr


def _drive(rec, v0=13.0, coast_s=6.0, brake=1.2, wait=10.0, op_long=False, lead_close=False, sign=False, pitch=0.0,
           t0=0.0, cruise_s=10.0):
  """Cruise, lift off (coast at -0.3), brake at `brake` to a stop, wait, drive off."""
  t, v, dt = t0, v0, 0.1
  def step(a, gas, brk):
    nonlocal t, v
    v = max(v + a * dt, 0.0)
    rec.update(t, v, a if v > 0 else 0.0, brk, gas, op_long, lead_close and v < 0.5, pitch,
               t0 + 12.0 if sign else None, {'lat': 45.0, 'lon': -93.0, 'bearing': 90})
    t += dt
  for _ in range(int(cruise_s / dt)):
    step(0.0, True, False)
  for _ in range(int(coast_s / dt)):
    step(-0.3, False, False)
  while v > 0.0:
    step(-brake, False, True)
  for _ in range(int(wait / dt)):
    step(0.0, False, True)
  for _ in range(30):
    step(1.5, True, False)


def test_your_stop_is_recorded_with_the_numbers():
  out = []
  _drive(hr.HabitRecorder(out.append), wait=10.0)
  [r] = out
  assert r['kind'] == 'light' and r['wait_s'] >= 9.9  # waited first in line
  assert 11.0 < r['onset_v'] < 13.1 and r['gas_off_m'] > r['brake_m'] > 0
  assert abs(r['mean_decel'] - 0.8) < 0.3 and abs(r['peak_decel'] - 1.2) < 0.01
  assert r['lat'] == 45.0 and r['grade_pct'] == 0.0


def test_kinds():
  out = []
  _drive(hr.HabitRecorder(out.append), wait=2.0, sign=True)
  _drive(hr.HabitRecorder(out.append), wait=2.0)
  assert [r['kind'] for r in out] == ['sign', 'other']


def test_left_out():
  for kw in ({'op_long': True}, {'lead_close': True}, {'v0': 30.0}, {'v0': 4.0, 'coast_s': 0.5}):
    out = []
    _drive(hr.HabitRecorder(out.append), **kw)
    assert out == [], kw


def test_downhill_grade_and_file(tmp_path):
  out = []
  _drive(hr.HabitRecorder(out.append), pitch=-0.06)
  assert out[0]['grade_pct'] < -5.5
  p = tmp_path / "h.jsonl"
  for i in range(7):
    hr.append(dict(out[0], n=i), path=p, max_lines=5)
  rows = hr.load(p)
  assert [r['n'] for r in rows] == [2, 3, 4, 5, 6]
  text = hr.summary(rows)
  assert "5 of your stops" in text and "light" in text and "downhill" in text
  assert "no stops recorded" in hr.summary([])
