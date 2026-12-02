import json

from openpilot.selfdrive.controls.lib import map_stops as ms
from openpilot.selfdrive.controls.lib import stop_learner as sl

SIGN = bytes([sl.TSR_VERSION, sl.TSR_STOP])


def _approach(learner, t0=0.0, sign_at=5.0, lead_close=False, speed=10.0, crawl=False):
  """Drive at `speed`, see a stop sign at sign_at s, brake to a stop, wait. Returns whether it counted."""
  hits = []
  t = t0
  v = 3.0 if crawl else speed
  while t < t0 + 15.0:
    tsr = SIGN if abs(t - (t0 + sign_at)) < 0.05 else None
    if t > t0 + 8.0:
      v = max(0.0, v - 0.3)
    hits.append(learner.update(t, v, tsr, lead_close) == 'sign')
    t += 0.1
  return sum(hits)


def test_full_stop_after_a_stop_sign_counts_once():
  assert _approach(sl.StopLearner("d1")) == 1


def test_not_counted_without_a_sign_in_a_queue_or_crawling():
  ln = sl.StopLearner("d1")
  hits = 0
  t = 0.0
  for v in [10.0] * 80 + [max(0.0, 10.0 - 0.3 * i) for i in range(60)]:
    hits += ln.update(t, v, None, False) == 'sign'
    t += 0.1
  assert hits == 0  # stopped, but no stop sign seen: a red light or traffic
  assert _approach(sl.StopLearner("d1"), lead_close=True) == 0  # behind a stopped car
  assert _approach(sl.StopLearner("d1"), crawl=True) == 0  # creeping in a queue, never really moving


def test_a_sign_far_back_doesnt_count():
  ln = sl.StopLearner("d1")
  hits, t = 0, 0.0
  for i in range(400):  # sign at 1 s, then 30 s at 10 m/s (300 m) before stopping
    v = 10.0 if i < 310 else max(0.0, 10.0 - 0.3 * (i - 310))
    hits += ln.update(t, v, SIGN if i == 10 else None, False) == 'sign'
    t += 0.1
  assert hits == 0


def test_two_drives_make_it_your_stop(tmp_path):
  cands, mine = tmp_path / "learned.json", tmp_path / "mine.json"
  kw = {"cands_path": cands, "mine_path": mine, "now": 1_800_000_000}
  assert sl.record_sighting(45.006696, -93.017683, 70, "a", **kw) == "new"
  assert sl.record_sighting(45.006700, -93.017690, 74, "a", **kw) == "seen"  # same drive again
  assert ms.load_my_stops(mine) == []
  assert sl.record_sighting(45.006706, -93.017673, 76, "b", **kw) == "learned"
  [st] = ms.load_my_stops(mine)
  assert abs(st['lat'] - 45.006701) < 1e-5 and abs(st['bearing'] - 73) < 0.1 and st['note'].startswith("learned")
  assert json.loads(cands.read_text()) == []


def test_other_direction_or_far_is_a_different_stop(tmp_path):
  cands, mine = tmp_path / "learned.json", tmp_path / "mine.json"
  kw = {"cands_path": cands, "mine_path": mine}
  sl.record_sighting(45.00, -93.00, 70, "a", **kw)
  assert sl.record_sighting(45.00, -93.00, 250, "b", **kw) == "new"  # the other way
  assert sl.record_sighting(45.0005, -93.00, 70, "b", **kw) == "new"  # 55 m away
  assert len(sl.load_candidates(cands)) == 3 and ms.load_my_stops(mine) == []


def test_known_and_signal_checks():
  mine = [{'lat': 45.009732, 'lon': -93.001503, 'bearing': 50}]
  assert sl.known_near(45.009564, -93.001646, 53, mine, [])  # 23 m, same way
  assert not sl.known_near(45.009564, -93.001646, 233, mine, [])  # 23 m, other way
  assert sl.known_near(45.00, -93.00, 0, [], [(45.0001, -93.00)])  # an OpenStreetMap stop 11 m away
  assert sl.signal_near(45.00, -93.00, [(45.0003, -93.00)])
  assert not sl.signal_near(45.00, -93.00, [(45.001, -93.00)])


def _light(learner, wait, lead_close=False, sign=False, t0=0.0):
  """Drive, stop (first in line unless lead_close), wait `wait` s, drive off. Returns what update() said."""
  out, t = [], t0
  seq = [10.0] * 50 + [max(0.0, 10.0 - 0.5 * i) for i in range(21)] + [0.0] * int(wait * 10) + [1.0, 3.0, 6.0]
  for i, v in enumerate(seq):
    r = learner.update(t, v, SIGN if (sign and i == 40) else None, lead_close)
    if r:
      out.append(r)
    t += 0.1
  return out


def test_a_wait_first_in_line_is_a_light_when_you_move_off():
  assert _light(sl.StopLearner("d"), 30.0) == ['light']
  assert _light(sl.StopLearner("d"), 2.0) == []  # a short stop: a yield or a stop sign the camera missed
  assert _light(sl.StopLearner("d"), 30.0, lead_close=True) == []  # behind another car: not at the line
  assert _light(sl.StopLearner("d"), 30.0, sign=True) == ['sign']  # a stop sign, learned as one
  assert _light(sl.StopLearner("d"), 600.0) == []  # 10 minutes: parked, not a light


def test_lights_learned_on_two_drives(tmp_path):
  cands, mine = tmp_path / "lights.json", tmp_path / "my_lights.json"
  kw = {"cands_path": cands, "mine_path": mine, "what": "light"}
  assert sl.record_sighting(45.10, -93.09, 90, "a", **kw) == "new"
  assert sl.record_sighting(45.10001, -93.09, 92, "b", **kw) == "learned"
  [lt] = ms.load_my_lights(mine)
  assert lt['note'].startswith("learned") and ms.load_my_stops(tmp_path / "my_stops.json") == []
