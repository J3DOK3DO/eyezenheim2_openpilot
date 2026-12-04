from openpilot.selfdrive.blindspot import resets


def test_resetting_then_back_once_each(tmp_path):
  p = str(tmp_path / 'reset.json')
  assert resets.read_reset(p) is None
  resets.note_reset('hub', p, now=100.0)
  w = resets.ResetWatch()
  t = resets.read_reset(p)
  assert w.update(t, True, 100.2) == 'resetting' and w.message(100.2) == resets.RESETTING_TEXT
  assert w.update(t, True, 101.0) is None  # still the old pictures, a moment after: not "back" yet
  assert w.update(t, False, 103.0) is None
  assert w.update(t, True, 110.0) == 'back' and w.message(111.0) == resets.BACK_TEXT
  assert w.update(t, True, 120.0) is None and w.message(120.0) is None  # said once, shown a moment
  resets.note_reset('restart', p, now=200.0)
  assert w.update(resets.read_reset(p), False, 200.5) == 'resetting'


def test_a_reset_that_never_comes_back_stops_saying_resetting():
  w = resets.ResetWatch()
  assert w.update(10.0, False, 10.0) == 'resetting'
  assert w.update(10.0, False, 10.0 + resets.RESETTING_MAX_S) is None and w.message(80.0) is None
  assert resets.ResetWatch().update(10.0, False, 10.0 + resets.RESETTING_MAX_S + 1) is None  # an old note: nothing
