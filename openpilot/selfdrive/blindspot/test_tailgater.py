import json

from openpilot.selfdrive.blindspot import tailgater as tg
from openpilot.selfdrive.controls.lib import tailgate_gap

DT = 0.2  # ~5 detector results a second
HWY = 29.0  # m/s, 65 mph


def _box(width, cx=320, bottom=420):
  return (cx - width / 2, bottom - width * 0.8, cx + width / 2, bottom, 0.9)


def _width_at(dist):
  return tg.focal_px() * tg.CAR_WIDTH_M / dist


def _run(tr, seconds, boxes_at, v, t0=0.0):
  t, states = t0, []
  for _ in range(int(round(seconds / DT))):
    t += DT
    states.append(tr.update(boxes_at(t), t, v(t) if callable(v) else v))
  return t, states


def test_close_follower_on_the_highway_is_a_tailgater():
  tr = tg.TailgaterTracker()
  w = _width_at(15.0)  # 15 m at 65 mph: about 0.5 s
  t, states = _run(tr, 5.0, lambda t: [_box(w)], HWY)
  assert not any(states[:int(tg.MIN_TRACK_S / DT)])  # not before the car has followed a while
  assert states[-1] and 0.4 < tr.gap < 0.6 and abs(tr.dist - 15.0) < 0.5


def test_normal_gap_is_not():
  tr = tg.TailgaterTracker()
  _, states = _run(tr, 10.0, lambda t: [_box(_width_at(45.0))], HWY)  # ~1.6 s
  assert not any(states)


def test_town_speed_never_counts():
  tr = tg.TailgaterTracker()
  _, states = _run(tr, 10.0, lambda t: [_box(_width_at(5.0))], 8.0)  # 5 m at 18 mph: normal in town
  assert not any(states)


def test_parked_car_we_drive_away_from_is_not_followed():
  tr = tg.TailgaterTracker()
  # passes 4 m behind and falls away at our 30 m/s: shrinks fast, and it's lost once it's too far to see
  _, states = _run(tr, 4.0, lambda t: [_box(_width_at(4.0 + HWY * t))], HWY)
  assert not any(states)


def test_own_rear_shelf_and_cars_beside_are_ignored():
  tr = tg.TailgaterTracker()
  shelf = (0, 300, 630, 479, 0.6)  # the detector boxing our rear shelf
  beside = _box(_width_at(8.0), cx=560)  # next lane
  _, states = _run(tr, 8.0, lambda t: [shelf, beside], HWY)
  assert not any(states) and tr.track is None


def test_ends_when_the_gap_opens_or_the_car_is_gone():
  tr = tg.TailgaterTracker()
  t, s = _run(tr, 5.0, lambda t: [_box(_width_at(15.0))], HWY)
  assert s[-1]
  t, s = _run(tr, 1.0, lambda t: [_box(_width_at(50.0))], HWY, t)  # dropped back (a new car, by size)
  assert s[-1]  # not instantly: it often closes in again
  t, s = _run(tr, 3.0, lambda t: [], HWY, t)  # gone
  assert not s[-1]


def test_slowing_down_ends_it():
  tr = tg.TailgaterTracker()
  t, s = _run(tr, 5.0, lambda t: [_box(_width_at(15.0))], HWY)
  assert s[-1]
  _, s = _run(tr, 1.0, lambda t: [_box(_width_at(15.0))], 8.0, t)
  assert not s[-1]


def test_status_file_is_what_tailgate_gap_reads(tmp_path, monkeypatch):
  p = tmp_path / "rear.json"
  tg.write_status(True, 0.52, 15.04, path=str(p))
  data = json.loads(p.read_text())
  assert data['tailgater'] is True and data['gap'] == 0.52 and data['dist'] == 15.0
  assert tailgate_gap.read_tailgater(data['time'] + 0.1, str(p))
  assert not tailgate_gap.read_tailgater(data['time'] + 5.0, str(p))  # stale: nothing


def test_distance_from_width():
  assert abs(tg.distance_m(tg.focal_px() * 1.8 / 10.0) - 10.0) < 1e-6
  assert abs(tg.focal_px(90.0) - 320.0) < 1e-6
