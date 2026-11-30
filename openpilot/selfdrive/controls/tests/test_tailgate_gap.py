import json

import pytest

from openpilot.selfdrive.controls.lib import tailgate_gap as tg

DT = 0.05


class FakeParams:
  def __init__(self, on=True):
    self.on = on

  def get_bool(self, key):
    assert key == "TailgateGap"
    return self.on


def _status(path, now, tailgater=True):
  path.write_text(json.dumps({'time': now, 'tailgater': tailgater}))


def _run(gap, path, t0, seconds, tailgater=None):
  t = t0
  for _ in range(int(round(seconds / DT))):
    t += DT
    if tailgater is not None:
      _status(path, t, tailgater)
    gap.update(t)
  return t


def test_no_detector_no_change(tmp_path):
  gap = tg.TailgateGap(DT, str(tmp_path / "missing.json"), FakeParams())
  _run(gap, tmp_path / "missing.json", 0.0, 20.0)
  assert gap.extra == 0.0


def test_opens_slowly_then_holds_then_closes(tmp_path):
  p = tmp_path / "rear.json"
  gap = tg.TailgateGap(DT, str(p), FakeParams())
  t = _run(gap, p, 0.0, 5.0, tailgater=True)
  assert gap.extra == pytest.approx(5.0 * tg.RAMP_UP, abs=0.02)  # ramps, no jump
  t = _run(gap, p, t, 10.0, tailgater=True)
  assert gap.extra == pytest.approx(tg.EXTRA_T_FOLLOW)
  t = _run(gap, p, t, tg.HOLD - 1.0, tailgater=False)
  assert gap.extra == pytest.approx(tg.EXTRA_T_FOLLOW)  # tailgater dropped back: keep the room a while
  _run(gap, p, t, 1.0 + tg.EXTRA_T_FOLLOW / tg.RAMP_DOWN + 1.0, tailgater=False)
  assert gap.extra == 0.0


def test_stale_status_is_no_tailgater(tmp_path):
  p = tmp_path / "rear.json"
  _status(p, 0.0, True)  # the detector wrote once and stopped
  gap = tg.TailgateGap(DT, str(p), FakeParams())
  _run(gap, p, 0.0, 30.0)
  assert gap.extra < 0.1  # at most a blip before it went stale, then back to normal
  assert not gap.tailgater


def test_toggle_off(tmp_path):
  p = tmp_path / "rear.json"
  gap = tg.TailgateGap(DT, str(p), FakeParams(on=False))
  _run(gap, p, 0.0, 20.0, tailgater=True)
  assert gap.extra == 0.0


def test_bad_status_file(tmp_path):
  p = tmp_path / "rear.json"
  for junk in ("", "{", "[]", '{"tailgater": true, "time": "x"}'):
    p.write_text(junk)
    assert tg.read_tailgater(1.0, str(p)) is False
