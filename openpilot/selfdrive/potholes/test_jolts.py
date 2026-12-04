import math

from openpilot.selfdrive.potholes import jolts

HZ = 104.0
G = (0.3, 0.2, 9.81)  # gravity, comma tilted a little


def _run(det, seconds, shake=lambda t: (0.0, 0.0, 0.0), slow=lambda t: (0.0, 0.0, 0.0), t0=0.0):
  out = []
  for i in range(int(seconds * HZ)):
    t = t0 + i / HZ
    a = [g + s + k for g, s, k in zip(G, slow(t), shake(t), strict=True)]
    hit = det.update(t, a)
    if hit is not None:
      out.append(hit)
  return out


def _pulse(at, size, width=0.03):
  return lambda t: (0.0, 0.0, size) if at <= t < at + width else (0.0, 0.0, 0.0)


def test_braking_turning_and_road_hum_arent_jolts():
  det = jolts.JoltDetector()
  def slow(t):  # firm braking, a long bend
    return (-3.0 * min(t / 2.0, 1.0), 2.0 * math.sin(t / 3.0), 0.0)

  def hum(t):
    return (0.0, 0.3 * math.sin(2 * math.pi * 15 * t), 0.5 * math.sin(2 * math.pi * 11 * t))
  assert _run(det, 20.0, shake=hum, slow=slow) == []


def test_a_pothole_is_one_jolt_at_the_moment_it_hit():
  det = jolts.JoltDetector()
  def hole(t):  # front wheels, then the rear ones 0.15 s later
    return tuple(a + b for a, b in zip(_pulse(5.0, 9.0)(t), _pulse(5.15, 6.0)(t), strict=True))
  hits = _run(det, 8.0, shake=hole)
  assert len(hits) == 1
  assert abs(hits[0].t - 5.0) < 0.02 and hits[0].peak > 6.0


def test_two_potholes_a_second_apart_are_two():
  det = jolts.JoltDetector()
  def holes(t):
    return tuple(a + b for a, b in zip(_pulse(3.0, 8.0)(t), _pulse(4.0, 8.0)(t), strict=True))
  assert len(_run(det, 6.0, shake=holes)) == 2


def test_nothing_while_it_settles_or_after_a_gap():
  det = jolts.JoltDetector()
  assert _run(det, 2.0, shake=_pulse(0.2, 9.0)) == []  # in the first second: still settling
  assert _run(det, 2.0, shake=_pulse(0.3, 9.0), t0=10.0) == []  # samples stopped for a while: settle again


def test_where_the_car_was_when_it_hit():
  tr = jolts.Track()
  for i in range(20):  # heading north at 20 m/s, a fix every 0.1 s
    tr.add(i * 0.1, 45.0 + i * 2.0 / jolts.EARTH_R * 180 / math.pi, -93.0, 0.0, 20.0)
  lat, lon, bearing, speed = tr.at(1.05)  # between two fixes: moved on 1 m from the nearer one
  assert abs(jolts.distance_m(lat, lon, 45.0, -93.0) - 21.0) < 0.5
  assert tr.at(9.0) is None  # no fix near then


def _j(lat, lon, bearing, drive, peak=5.0, t=0.0):
  return {'lat': lat, 'lon': lon, 'bearing': bearing, 'drive': drive, 'peak': peak, 't': t}


def test_spots_count_drives_and_keep_directions_apart():
  m = 1 / 111_000  # ~1 m of latitude
  js = [_j(45.0, -93.0, 90, 'a', 6.0), _j(45.0 + 4 * m, -93.0, 95, 'b', 8.0), _j(45.0 - 3 * m, -93.0, 85, 'c'),
        _j(45.0 + 2 * m, -93.0, 270, 'a'),  # the other lane, going the other way
        _j(45.0 + 300 * m, -93.0, 90, 'a')]  # 300 m on: another spot
  found = jolts.spots(js)
  assert [len(s.drives) for s in found] == [3, 1, 1]
  assert found[0].hits == 3 and found[0].worst == 8.0
  assert jolts.distance_m(found[0].lat, found[0].lon, 45.0, -93.0) < 3.0


def test_file_round_trip_and_kml(tmp_path):
  p = tmp_path / 'jolts.jsonl'
  jolts.write_jolt(jolts.Jolt(45.0, -93.0, 90.0, 15.0, 7.25, 'd1'), p)
  jolts.write_jolt(jolts.Jolt(45.00001, -93.0, 92.0, 14.0, 5.0, 'd2'), p)
  with open(p, 'a') as f:
    f.write('{"cut off by a power los')  # a half-written line is skipped
  js = jolts.read_jolts(p)
  assert len(js) == 2 and js[0]['peak'] == 7.2
  kml = jolts.to_kml(jolts.spots(js))
  assert '<coordinates>-93.000000,45.000005,0</coordinates>' in kml and 'felt on 2 drive(s)' in kml


def _spot(lat, lon, bearing, drives):
  s = jolts.Spot(lat, lon, bearing)
  s.drives = set(range(drives))
  return s


def _drive_north(w, lat0, speed=27.0, seconds=20.0, t0=0.0, full=False):
  """Drive north from lat0 at speed, GPS 10 times a second; (seconds into the drive, metres ahead) of each warning
  (with full: (seconds, the warning))."""
  out = []
  for k in range(int(seconds * 10)):
    lat = lat0 + (speed * k * 0.1) / jolts.EARTH_R * 180 / math.pi
    out += [(k * 0.1, x if full else x.dist) for x in w.update(lat, -93.0, 0.0, speed, t0 + k * 0.1)]
  return out


def test_warns_once_about_5_seconds_before_a_known_spot():
  m = 180 / math.pi / jolts.EARTH_R  # 1 m of latitude
  w = jolts.Warner([_spot(45.0 + 300 * m, -93.0, 2, drives=3)])
  hits = _drive_north(w, 45.0, speed=27.0)  # 60 mph, 300 m away: reached after ~11 s
  assert len(hits) == 1
  t, d = hits[0]
  assert 130 < d <= 135.1 and 5.5 < t < 6.5  # 5 s ahead at 27 m/s


def test_no_warning_for_one_off_bumps_other_lanes_or_the_other_way():
  m = 180 / math.pi / jolts.EARTH_R
  e = 1 / (jolts.EARTH_R * math.cos(math.radians(45.0))) * 180 / math.pi  # 1 m of longitude here
  w = jolts.Warner([_spot(45.0 + 200 * m, -93.0, 0, drives=1),  # felt once: not yet
                    _spot(45.0 + 200 * m, -93.0 + 25 * e, 0, drives=3),  # 25 m to the side: another road
                    _spot(45.0 + 250 * m, -93.0, 180, drives=3)])  # the other direction
  assert _drive_north(w, 45.0) == []


def test_warns_again_on_the_next_approach():
  m = 180 / math.pi / jolts.EARTH_R
  w = jolts.Warner([_spot(45.0 + 200 * m, -93.0, 0, drives=3)])
  assert len(_drive_north(w, 45.0)) == 1
  w.update(45.0 + 2000 * m, -93.0, 0.0, 27.0, 100.0)  # far past it
  assert len(_drive_north(w, 45.0, t0=200.0)) == 1  # next time round


def test_warning_note_round_trip(tmp_path):
  p = str(tmp_path / 'ahead.json')
  jolts.write_warning(jolts.PotholeWarning(4, 133.4, 'rough', 5, 12.34), 100.0, p)
  w = jolts.read_warning(100.5, p)
  assert w['id'].startswith('4-') and w['dist'] == 133 and w['kind'] == 'rough' and w['count'] == 5 and w['show'] == 12.3
  assert jolts.read_warning(103.0, p) is None  # stale
  assert jolts.read_warning(100.0, str(tmp_path / 'none.json')) is None


def test_a_rough_stretch_is_one_warning_until_past_it():
  m = 180 / math.pi / jolts.EARTH_R
  holes = [_spot(45.0 + (300 + 40 * k) * m, -93.0, 0, drives=3) for k in range(5)]  # 5 potholes, 40 m apart
  hits = _drive_north(jolts.Warner(holes), 45.0, speed=13.0, seconds=40.0, full=True)  # 30 mph through all of them
  assert len(hits) == 1
  t, w = hits[0]
  assert w.kind == 'rough' and w.count == 5
  assert abs(w.dist - 91.0) < 2.0 and 17.0 < w.show_s < 24.0  # 7 s ahead (a street); up until past the last one


def test_two_close_together_say_pothole_once_and_a_lone_one_later_still_warns():
  m = 180 / math.pi / jolts.EARTH_R
  holes = [_spot(45.0 + 300 * m, -93.0, 0, drives=3), _spot(45.0 + 340 * m, -93.0, 0, drives=3),  # a pair
           _spot(45.0 + 1000 * m, -93.0, 0, drives=3)]  # a lone one, well after
  hits = _drive_north(jolts.Warner(holes), 45.0, speed=27.0, seconds=40.0, full=True)
  assert [(w.kind, w.count) for _, w in hits] == [('pothole', 2), ('pothole', 1)]


def test_at_most_one_warning_every_10_seconds():
  m = 180 / math.pi / jolts.EARTH_R
  holes = [_spot(45.0 + 300 * m, -93.0, 0, drives=3), _spot(45.0 + 420 * m, -93.0, 0, drives=3)]  # 120 m apart: two
  hits = _drive_north(jolts.Warner(holes), 45.0, speed=27.0, seconds=30.0, full=True)
  assert len(hits) == 1  # the second came up 4.4 s after the first: within the 10 s, and passed before it was over


def _shake(t0, kind):
  """A speed bump: the car pushed up, then down, over ~0.35 s. A pothole: a sharp drop, then the hit, in ~0.08 s.
  Along gravity's direction (G is mostly +z)."""
  def f(t):
    u = t - t0
    if kind == 'bump' and 0 <= u < 0.35:
      return (0.0, 0.0, 7.0 * math.sin(2 * math.pi * u / 0.35))
    if kind == 'hole' and 0 <= u < 0.08:
      return (0.0, 0.0, -9.0 * math.sin(2 * math.pi * u / 0.08))
    return (0.0, 0.0, 0.0)
  return f


def test_which_way_the_car_went_first_and_for_how_long():
  bump = _run(jolts.JoltDetector(), 4.0, shake=_shake(2.0, 'bump'))
  hole = _run(jolts.JoltDetector(), 4.0, shake=_shake(2.0, 'hole'))
  assert len(bump) == 1 and len(hole) == 1
  assert bump[0].up_first is True and hole[0].up_first is False
  assert bump[0].dur > 2 * hole[0].dur


def test_speed_bump_or_pothole():
  c = jolts.classify
  assert c([5.0, 6.0], [3.0, 2.5], [1, 1]) == 'bump'  # slowed down for it, up first, slow
  assert c([7.0, 8.0], [None, None], [1, 1]) == 'bump'  # up first and slow (didn't brake much)
  assert c([7.0, 8.0], [0.2, 0.0], [0, 0]) == 'pothole'  # slow, but no slowing and dropped first: a hole
  assert c([12.0, 14.0], [3.0, 3.0], [1, 1]) == 'pothole'  # at 30 mph: not a speed bump
  assert c([5.0], [None], [None]) == 'bump' and c([8.0], [None], [None]) == 'pothole'  # older jolts: only speed known


def test_speed_bumps_and_potholes_are_warned_about_separately():
  m = 180 / math.pi / jolts.EARTH_R
  bump = _spot(45.0 + 300 * m, -93.0, 0, drives=3)
  bump.speeds, bump.slowed, bump.ups = [5.0, 6.0], [3.0, 3.0], [1, 1]
  hole = _spot(45.0 + 340 * m, -93.0, 0, drives=3)  # 40 m on: close, but a different kind
  hole.speeds, hole.ups = [12.0, 12.0], [0, 0]
  hits = _drive_north(jolts.Warner([bump, hole]), 45.0, speed=13.0, seconds=40.0, full=True)
  assert [(w.kind, w.count) for _, w in hits] == [('bump', 1), ('pothole', 1)]  # a different kind: both, 3 s apart
  assert 2.5 <= hits[1][0] - hits[0][0] < 3.5
  hits = _drive_north(jolts.Warner([hole]), 45.0, speed=13.0, seconds=40.0, full=True)
  assert [(w.kind, w.count) for _, w in hits] == [('pothole', 1)]


def test_your_own_reports_warn_right_away_either_way(tmp_path):
  p = tmp_path / 'reported.jsonl'
  m = 180 / math.pi / jolts.EARTH_R
  jolts.add_report(45.0 + 300 * m, -93.0, 'pothole', path=p)
  jolts.add_report(45.0 + 400 * m, -93.0, 'bump', bearing=0, note='Maple St', path=p)
  found = jolts.reported_spots(p)
  assert [s.kind for s in found] == ['pothole', 'bump'] and found[0].bearing is None
  hits = _drive_north(jolts.Warner(found), 45.0, speed=13.0, seconds=40.0, full=True)  # never felt: warns anyway
  assert [w.kind for _, w in hits] == ['pothole', 'bump']
  # going the other way: the pothole (no heading given) still warns, the northbound-only bump doesn't
  w = jolts.Warner(found)
  south = []
  for k in range(400):
    south += w.update(45.0 + (700 - 1.3 * k) * m, -93.0, 180.0, 13.0, k * 0.1)
  assert [x.kind for x in south] == ['pothole']
  assert jolts.remove_report(2, p)['kind'] == 'bump' and len(jolts.read_reports(p)) == 1
  assert jolts.remove_report(5, p) is None


def test_a_bit_earlier_on_surface_streets():
  m = 180 / math.pi / jolts.EARTH_R
  street = _drive_north(jolts.Warner([_spot(45.0 + 400 * m, -93.0, 0, drives=3)]), 45.0, speed=13.4, seconds=40.0)  # 30 mph
  freeway = _drive_north(jolts.Warner([_spot(45.0 + 400 * m, -93.0, 0, drives=3)]), 45.0, speed=29.0)  # 65 mph
  slow = _drive_north(jolts.Warner([_spot(45.0 + 400 * m, -93.0, 0, drives=3)]), 45.0, speed=5.0, seconds=90.0)  # 11 mph
  assert 92 < street[0][1] <= 94  # 7 s at 30 mph
  assert 143 < freeway[0][1] <= 145.1  # still 5 s at 65 mph
  assert 44 < slow[0][1] <= 45.1  # never closer than 45 m


def test_forget_fixed_spots(tmp_path, capsys, monkeypatch):
  m = 180 / math.pi / jolts.EARTH_R
  jp, rp = tmp_path / 'jolts.jsonl', tmp_path / 'reported.jsonl'
  for d in ('a', 'b', 'c'):
    jolts.write_jolt(jolts.Jolt(45.0, -93.0, 0.0, 12.0, 6.0, d), jp)  # spot 1, northbound
    jolts.write_jolt(jolts.Jolt(45.0 + 3 * m, -93.0, 180.0, 12.0, 6.0, d), jp)  # the other lane, southbound
    jolts.write_jolt(jolts.Jolt(45.0 + 500 * m, -93.0, 0.0, 12.0, 6.0, d), jp)  # 500 m on
  jolts.add_report(45.0 + 10 * m, -93.0, path=rp)
  # one spot, by itself: only its own direction
  monkeypatch.setattr(jolts, 'JOLTS_PATH', jp)
  monkeypatch.setattr(jolts, 'REPORTED_PATH', rp)
  first = [s for s in jolts.spots(jolts.read_jolts(jp)) if len(s.drives) >= jolts.WARN_MIN_DRIVES]
  n = next(i for i, s in enumerate(first, 1) if s.bearing == 0 and abs(s.lat - 45.0) < 1e-5)
  jolts.main(['fixed', str(n)])
  left = jolts.spots(jolts.read_jolts(jp))
  assert len(left) == 2 and {s.bearing for s in left} == {0, 180}  # the southbound one and the one 500 m on stay
  assert len(jolts.read_reports(rp)) == 1  # reports are only removed with unreport or fixed-near
  # everything around a place: both lanes and the report
  assert jolts.forget_near(45.0, -93.0, 50.0, path=jp, reports_path=rp) == (3, 1)  # the southbound lane's 3 jolts, and the report
  assert len(jolts.spots(jolts.read_jolts(jp))) == 1 and jolts.read_reports(rp) == []
  assert 'forgot spot' in capsys.readouterr().out


def _pass_over(watcher, lat0, lane_m=0.0, speed=12.0, steer_at=None, blinker_at=None, swerve_at=None, lanes=True):
  """Drive north 120 m from 60 m before lat0, lane_m east of it; the passes the watcher reports. *_at: metres before
  the spot where the driver steers / the blinker is on / the car is 0.8 m off the lane's center."""
  m = 180 / math.pi / jolts.EARTH_R
  e = 1 / (jolts.EARTH_R * math.cos(math.radians(45.0))) * 180 / math.pi
  out = []
  for k in range(120):
    before = 60 - k
    off = 0.8 if swerve_at is not None and abs(before - swerve_at) < 5 else 0.1
    out += watcher.update(lat0 + (-60 + k) * m, -93.0 + lane_m * e, 0.0, speed, k / speed,
                          steered=steer_at is not None and abs(before - steer_at) < 3,
                          blinker=blinker_at is not None and abs(before - blinker_at) < 10,
                          lane_offset=off if lanes else None)
  return out


def test_driving_right_over_a_pothole_counts_as_a_pass():
  hole = _spot(45.0, -93.0, 0, drives=3)
  w = jolts.PassWatcher([hole])
  assert [v for _, _, v in _pass_over(w, 45.0)] == ['clean']
  assert _pass_over(jolts.PassWatcher([hole]), 45.0, lane_m=8.0) == []  # the next lane over: not a pass
  bump = _spot(45.0, -93.0, 0, drives=3)
  bump.fixed_kind = 'bump'
  assert _pass_over(jolts.PassWatcher([bump]), 45.0) == []  # speed bumps aren't cleared this way


def test_three_smooth_passes_in_a_row_clear_it(tmp_path):
  kw = {'passes_path': tmp_path / 'passes.json', 'jolts_path': tmp_path / 'jolts.jsonl',
        'reports_path': tmp_path / 'reported.jsonl', 'cleared_path': tmp_path / 'cleared.jsonl'}
  for d in ('a', 'b', 'c'):
    jolts.write_jolt(jolts.Jolt(45.0, -93.0, 0.0, 12.0, 6.0, d), kw['jolts_path'])
  hole = jolts.spots(jolts.read_jolts(kw['jolts_path']))[0]
  assert not jolts.passed(hole, 'smooth', **kw) and not jolts.passed(hole, 'smooth', **kw)
  assert not jolts.passed(hole, 'hit', **kw)  # hit it: still there, count starts over
  assert not jolts.passed(hole, 'smooth', **kw) and not jolts.passed(hole, 'smooth', **kw)
  assert not jolts.passed(hole, 'dodged', **kw)  # steered around it: most likely still there, starts over too
  assert not jolts.passed(hole, 'smooth', **kw) and not jolts.passed(hole, 'smooth', **kw)
  assert not jolts.passed(hole, 'unclear', **kw)  # a lane change: changes nothing
  assert jolts.passed(hole, 'smooth', **kw)  # the third smooth pass in a row
  assert jolts.read_jolts(kw['jolts_path']) == []  # forgotten


def test_a_smoothly_passed_report_or_shared_spot_is_cleared(tmp_path):
  kw = {'passes_path': tmp_path / 'passes.json', 'jolts_path': tmp_path / 'jolts.jsonl',
        'reports_path': tmp_path / 'reported.jsonl', 'cleared_path': tmp_path / 'cleared.jsonl'}
  jolts.add_report(45.0, -93.0, path=kw['reports_path'])
  rep = jolts.reported_spots(kw['reports_path'])[0]
  for _ in range(3):
    jolts.passed(rep, 'smooth', **kw)
  assert jolts.read_reports(kw['reports_path']) == []  # your report removed
  friend = jolts.Spot(46.0, -93.0, 90)
  friend.source = 'shared'
  for _ in range(3):
    jolts.passed(friend, 'smooth', **kw)
  assert jolts.is_cleared(46.0, -93.0, 92, kw['cleared_path'])  # their spot: ignored on this comma
  assert not jolts.is_cleared(46.0, -93.0, 270, kw['cleared_path'])  # the other direction still counts


def test_steering_around_it_is_a_dodge_and_a_lane_change_cant_tell():
  hole = _spot(45.0, -93.0, 0, drives=3)
  verdict = lambda **kw: [v for _, _, v in _pass_over(jolts.PassWatcher([hole]), 45.0, **kw)]  # noqa: E731
  assert verdict(steer_at=20) == ['dodged']  # the driver turned the wheel just before it
  assert verdict(swerve_at=15) == ['dodged']  # swung off the lane's center
  assert verdict(steer_at=20, blinker_at=25) == ['unclear']  # changing lanes there
  assert verdict(lanes=False) == ['unclear']  # no lane lines: can't tell
  assert verdict(steer_at=55) == ['clean']  # steering well before (over 4 s at 27 mph): not about this pothole


def test_jolts_felt_under_the_old_lower_threshold_no_longer_count():
  weak = [{'lat': 45.0, 'lon': -93.0, 'bearing': 0.0, 'drive': d, 'v': 12.0, 'peak': 3.5, 't': 1.0} for d in 'abc']
  strong = [dict(j, peak=6.0) for j in weak]
  assert jolts.spots(weak) == [] and len(jolts.spots(strong)[0].drives) == 3


def test_quiet_around_home_and_other_places_drives_start_or_end():
  m = 180 / math.pi / jolts.EARTH_R
  home = (45.0, -93.0)
  places = jolts.ends_places({'a': {'start': home, 'end': (45.1, -93.0)}})
  by_home = _spot(45.0 + 300 * m, -93.0, 0, drives=3)  # the speed bump down the street
  away = _spot(45.0 + 2000 * m, -93.0, 0, drives=3)
  report = _spot(45.0 + 100 * m, -93.0, 0, drives=3)
  report.source = 'report'
  assert jolts.away_from([by_home, away, report], places) == [away, report]  # your own report by home still warns
  assert jolts.near_place(45.0 + 399 * m, -93.0, places) and not jolts.near_place(45.0 + 401 * m, -93.0, places)
