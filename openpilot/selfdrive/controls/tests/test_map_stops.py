"""Map stop signs: which OSM stops are ours, how far ahead, and how the stop-line assist uses them."""
import math
from types import SimpleNamespace

import numpy as np

import openpilot.selfdrive.controls.lib.map_stops as ms
import openpilot.selfdrive.controls.lib.stop_line_assist as sla

LAT0, LON0 = 45.0, -93.0
RES, SEC = ms.ROAD_RANK['residential'], ms.ROAD_RANK['secondary']


def ll(x, y):
  """metres east/north of the origin -> [lat, lon]"""
  return [LAT0 + y / ms.M_PER_DEG_LAT, LON0 + x / (ms.M_PER_DEG_LON * math.cos(math.radians(LAT0)))]


def town(stops, main_split=False):
  """A main road (secondary) west-east along y=0 crossing a side street (residential) south-north at x=0 (node X)."""
  pts = {'A': (-300, 0), 'B': (-100, 0), 'X': (0, 0), 'S': (80, 0), 'C': (200, 0),
         'D': (0, -200), 'G': (0, -50), 'E': (0, -15), 'F': (0, 200)}
  nodes = {k: ll(*v) for k, v in pts.items()}
  main = [[SEC, False, ['A', 'B', 'X']], [SEC, False, ['X', 'S', 'C']]] if main_split else [[SEC, False, ['A', 'B', 'X', 'S', 'C']]]
  side = [[RES, False, ['D', 'G', 'E', 'X', 'F']]]
  return ms.RoadMap([{'fetched': 0, 'nodes': nodes, 'ways': main + side, 'stops': stops}])


def stop(k='stop', d=None, all_way=False):
  return {'k': k, 'dir': d, 'all': all_way}


def ahead(m, x, y, bearing):
  s, sig = m.stops_ahead(*ll(x, y), bearing)
  return (None if s is None else round(s.dist)), (None if sig is None else round(sig))


def test_approach_stop_on_the_side_street():
  m = town({'E': stop()})
  assert ahead(m, 0, -100, 0) == (85, None)  # northbound: the stop is just before the main road
  assert ahead(m, 0, 100, 180) == (None, None)  # southbound: E comes after the intersection, not ours


def test_stop_at_the_intersection_node():
  m = town({'X': stop()})
  assert ahead(m, 0, -100, 0) == (100, None)  # side street meets a bigger road: ours
  assert ahead(m, -200, 0, 90) == (None, None)  # on the main road we might have the right of way: left out


def test_all_way_stop_applies_to_everyone():
  m = town({'X': stop(all_way=True)})
  assert ahead(m, -200, 0, 90) == (200, None)
  assert ahead(m, 0, -100, 0) == (100, None)


def test_direction_tags():
  m = town({'G': stop(d='forward')})  # forward = the side street's node order, south to north
  assert ahead(m, 0, -100, 0) == (50, None)
  assert ahead(m, 0, 100, 180) == (None, None)


def test_signals_are_reported_not_stopped_for_and_roads_are_followed():
  m = town({'S': stop('signal')}, main_split=True)  # the main road is two OSM ways, split at the intersection
  assert ahead(m, -200, 0, 90) == (None, 280)


def test_needs_a_road_heading_our_way():
  m = town({'E': stop()})
  assert m.match(*ll(0, -100), 45) is None  # 45 deg off the road
  assert m.match(*ll(60, -100), 0) is None  # 60 m off any road
  one = ms.RoadMap([{'fetched': 0, 'nodes': {'a': ll(0, 0), 'b': ll(0, 100)}, 'ways': [[RES, True, ['a', 'b']]], 'stops': {}}])
  assert one.match(*ll(0, 50), 0) is not None and one.match(*ll(0, 50), 180) is None  # one-way


def test_lookahead_limit():
  m = town({'E': stop()})
  assert ahead(m, 0, -199, 0)[0] == 184
  assert m.stops_ahead(*ll(0, -199), 0, lookahead=100.0)[0] is None


def test_compact_tile_and_cache(tmp_path):
  osm = {'elements': [
    {'type': 'node', 'id': 1, 'lat': 45.0, 'lon': -93.0, 'tags': {'highway': 'stop', 'direction': 'backward'}},
    {'type': 'node', 'id': 2, 'lat': 45.001, 'lon': -93.0},
    {'type': 'node', 'id': 3, 'lat': 45.002, 'lon': -93.0, 'tags': {'highway': 'traffic_signals'}},
    {'type': 'node', 'id': 4, 'lat': 45.003, 'lon': -93.0, 'tags': {'highway': 'stop', 'stop': 'all'}},
    {'type': 'way', 'id': 9, 'nodes': [1, 2, 3, 4], 'tags': {'highway': 'residential', 'oneway': 'yes'}},
  ]}
  t = ms.compact_tile(osm)
  assert t['stops'] == {'1': stop(d='backward'), '3': stop('signal'), '4': stop(all_way=True)}
  assert t['ways'] == [[RES, True, ['1', '2', '3', '4']]]
  tile = ms.tile_of(45.0005, -92.9999)
  ms.save_tile(tile, t, tmp_path)
  assert ms.load_tile(tile, tmp_path)['stops'] == t['stops'] and not ms.tile_stale(ms.load_tile(tile, tmp_path))
  assert ms.tile_stale(None) and ms.tile_stale({'fetched': 0})
  assert '"highway"~"^(motorway|' in ms.overpass_query(tile)


def test_status_file_roundtrip(tmp_path):
  p = str(tmp_path / 'm.json')
  ms.write_status(ms.StopAhead(84.96, 'E', True), 210.0, path=p)
  d = ms.read_status(d_now := __import__('time').monotonic(), path=p)
  assert d['stop_dist'] == 85.0 and d['stop_sure'] and d['signal_dist'] == 210.0
  assert ms.read_status(d_now + 10, path=p) is None  # stale


# ------------------------------------------------------------ stop-line assist
def _sm(v, x, t, lead=None):
  model = SimpleNamespace(velocity=SimpleNamespace(x=list(v), t=list(t)), position=SimpleNamespace(x=list(x)))
  return {'modelV2': model,
          'radarState': SimpleNamespace(leadOne=SimpleNamespace(present=lead is not None, dRel=lead or 0.0)),
          'selfdriveState': SimpleNamespace(experimentalMode=True, enabled=True),
          'carState': SimpleNamespace(gasPressed=False)}


def _assist(monkeypatch, status, map_on=True):
  monkeypatch.setattr(sla, "Params", lambda: SimpleNamespace(get_bool=lambda k: k == "StopLineAssist" or (map_on and k == "MapStopSigns")))
  clock = [1000.0]
  # like map_stopsd's file between its once-a-second updates: one reading, getting older
  monkeypatch.setattr(sla, "read_map_stop", lambda now: None if status is None else dict(status, time=1000.0))
  a = sla.StopLineAssist(0.05)
  return a, clock


T = np.linspace(0.0, 10.0, 33)


def _cruise(v0):
  v = np.full_like(T, v0)
  return v, v0 * T, T


def _run(a, clock, sm, v_ego, a_e2e, steps):
  out = a_e2e
  for _ in range(steps):
    clock[0] += 0.05
    a._update_map(v_ego, now=clock[0])
    out = a.update(sm, v_ego, a_e2e)
  return out


def _approach(monkeypatch, v0, stop_dist):
  """Drive toward a mapped stop sign with the model planning nothing; returns [(distance left, speed, accel)]."""
  a, clock = _assist(monkeypatch, {'stop_dist': stop_dist, 'stop_sure': True})
  v, odo, out = v0, 0.0, []
  while stop_dist - odo > sla.MAP_MARGIN and v > 0.5:
    clock[0] += 0.05
    a._update_map(v, now=clock[0])
    acc = a.update(_sm(*_cruise(v)), v, 0.0)
    out.append((stop_dist - odo, v, acc))
    odo += v * 0.05
    v = max(v + acc * 0.05, 0.0)
  return out


def test_slows_like_a_driver_from_afar(monkeypatch):
  prof = _approach(monkeypatch, 13.4, 220.0)  # 30 mph, the sign 220 m ahead
  acc = np.array([p[2] for p in prof])
  first = int(np.argmax(acc < -0.05))
  assert prof[first][0] > 100.0  # starts well before the sign
  assert acc[first:first + 40].min() > sla.MAP_COAST_A - 0.05  # lifts off first (2 s of coasting at most -0.35)
  assert acc.min() > -1.25  # one gentle, steady brake
  assert np.abs(np.diff(acc)).max() / 0.05 < sla.MAP_JERK + 0.05  # eased in, no steps
  assert prof[-1][1] < 4.0  # ~7 mph by the time the stop-sign stop takes over


def test_faster_approach_still_gentle(monkeypatch):
  prof = _approach(monkeypatch, 20.0, 249.0)  # 45 mph
  acc = np.array([p[2] for p in prof])
  assert acc.min() >= -sla.MAP_MAX_DECEL - 1e-6 and prof[-1][1] < 4.5


def test_no_early_slowdown_when_far_slow_lead_or_off(monkeypatch):
  a, clock = _assist(monkeypatch, {'stop_dist': 240.0, 'stop_sure': True})
  assert _run(a, clock, _sm(*_cruise(13.0)), 13.0, 0.0, 10) == 0.0  # needs less than MAP_ENGAGE yet
  a, clock = _assist(monkeypatch, {'stop_dist': 120.0, 'stop_sure': True})
  assert _run(a, clock, _sm(*_cruise(13.0), lead=60.0), 13.0, 0.0, 40) == 0.0  # a car before the stop
  a, clock = _assist(monkeypatch, {'stop_dist': 120.0, 'stop_sure': True}, map_on=False)
  assert _run(a, clock, _sm(*_cruise(13.0)), 13.0, 0.0, 40) == 0.0
  a, clock = _assist(monkeypatch, {'stop_dist': 120.0, 'stop_sure': False})
  assert _run(a, clock, _sm(*_cruise(13.0)), 13.0, 0.0, 40) == 0.0


def test_mapped_stop_confirms_the_models_rolling_stop(monkeypatch):
  # like 11:32:10 on 2026-12-01: the model slows to ~2 m/s about 25 m ahead and speeds up again; no TSR stop sign
  v = np.concatenate([np.linspace(8.0, 2.0, 12), np.linspace(2.0, 8.0, 21)])
  x = np.concatenate([[0.0], np.cumsum(np.diff(T) * (v[1:] + v[:-1]) / 2)])
  slow_x = float(x[int(np.argmin(v))])
  a, clock = _assist(monkeypatch, None)
  _run(a, clock, _sm(v, x, T), 8.0, -0.5, 5)
  assert a.sign_stop_at is None  # without a map stop: the rolling stop stays rolling
  a, clock = _assist(monkeypatch, {'stop_dist': slow_x + 3.0, 'stop_sure': True})
  _run(a, clock, _sm(v, x, T), 8.0, -0.5, 5)
  assert a.sign_stop_at is not None  # with one: a full stop at the sign


def test_my_own_stops(tmp_path):
  p = tmp_path / 'my_stops.json'
  # a stop OSM has on the intersection node of two equal roads: ambiguous, left out ...
  pts = {'A': (-200, 0), 'X': (0, 0), 'C': (200, 0), 'D': (0, -200), 'F': (0, 200)}
  nodes = {k: ll(*v) for k, v in pts.items()}
  tile = {'fetched': 0, 'nodes': nodes, 'ways': [[RES, False, ['A', 'X', 'C']], [RES, False, ['D', 'X', 'F']]],
          'stops': {'X': stop()}}
  assert ms.RoadMap([tile]).stops_ahead(*ll(-100, 0), 90)[0] is None
  # ... so add it yourself: 8 m before the corner, for eastbound traffic
  ms.add_my_stop(*ll(-8, -3), 90.0, 'Maple St at 2nd', path=p)
  mine = ms.load_my_stops(p)
  assert len(mine) == 1 and mine[0]['note'] == 'Maple St at 2nd'
  m = ms.RoadMap([tile], mine)
  s, _ = m.stops_ahead(*ll(-100, 0), 90)
  assert s is not None and abs(s.dist - 92) < 1.5 and s.node.startswith('mine:')
  assert m.stops_ahead(*ll(100, 0), 270)[0] is None  # westbound: not ours
  assert m.stops_ahead(*ll(0, -100), 0)[0] is None  # the cross street: not ours
  assert ms.load_my_stops(tmp_path / 'none.json') == []


def test_own_stops_work_without_map_tiles(tmp_path):
  p = tmp_path / 'my_stops.json'
  ms.add_my_stop(*ll(0, 80), 0.0, 'no tiles yet', path=p)
  empty = ms.RoadMap([], ms.load_my_stops(p))
  s, sig = empty.stops_ahead(*ll(0, 0), 0.0)
  assert s is not None and abs(s.dist - 80) < 1 and sig is None
  assert empty.stops_ahead(*ll(0, 0), 180.0)[0] is None  # heading away
  assert empty.stops_ahead(*ll(30, 0), 0.0)[0] is None  # 30 m to the side: not on our line


def _approach_with_model(monkeypatch, v0, stop_dist, node='mine:Birch Ln', model_stop=True):
  """Drive toward a stop with the model planning a rolling stop at the sign (slows to ~1.5 m/s there, then speeds
  up), like a test drive on 2026-12-01. Returns [(distance left, speed, accel)] until stopped or past it."""
  a, clock = _assist(monkeypatch, {'stop_dist': stop_dist, 'stop_sure': True, 'node': node})
  v, odo, out = v0, 0.0, []
  for _ in range(1200):
    rem = stop_dist - odo
    if rem < -3.0:
      break
    vs = np.maximum(np.minimum(v, 1.5 + 0.6 * np.abs(v * T - rem)), 0.0) if model_stop else np.full_like(T, v)
    x = np.concatenate([[0.0], np.cumsum(np.diff(T) * (vs[1:] + vs[:-1]) / 2)])
    clock[0] += 0.05
    a._update_map(v, now=clock[0])
    acc = a.update(_sm(vs, x, T), v, min(0.0, float(vs[2] - v)))
    out.append((rem, v, acc))
    odo += v * 0.05
    v = max(v + acc * 0.05, 0.0)
    if v < 0.05 and a.hold_t > 0.5:
      break
  return out


def test_own_stop_stops_at_the_mark(monkeypatch):
  prof = _approach_with_model(monkeypatch, 7.5, 80.0)  # 17 mph, 80 m out, like 13:25:26
  stopped = [p for p in prof if p[1] < 0.1]
  assert stopped, "should come to a full stop"
  rem_at_stop = stopped[0][0]
  assert 0.5 < rem_at_stop < 3.5  # ~1.5 m short of the mark, not 13 m
  assert min(p[2] for p in prof) > -1.6  # no jab


def test_own_stop_needs_the_model_to_see_something(monkeypatch):
  prof = _approach_with_model(monkeypatch, 7.5, 80.0, model_stop=False)
  assert min(p[1] for p in prof) > 1.0  # map alone slows us, never stops us


def _bend_model_path(radius=60.0, straight=40.0, n=33):
  """The model's path: 40 m straight north, then a right-hand bend of radius 60 m (x forward, y right)."""
  import math
  out = []
  for i in range(1, n):
    s = i * 6.0
    if s <= straight:
      out.append((s, 0.0))
    else:
      a = (s - straight) / radius
      out.append((straight + radius * math.sin(a), radius * (1 - math.cos(a))))
  return out


def test_own_stop_around_a_bend_found_on_the_model_path_without_map_tiles():
  import math
  lat0, lon0 = 45.0, -93.0
  path = _bend_model_path()
  # the stop is on the bend, 90 deg around it: heading east there; x north, y east (bearing 0)
  x, y = 40.0 + 60.0 * math.sin(math.pi / 2), 60.0 * (1 - math.cos(math.pi / 2))
  stop_lat = lat0 + x / ms.M_PER_DEG_LAT
  stop_lon = lon0 + y / (ms.M_PER_DEG_LON * math.cos(math.radians(lat0)))
  rm = ms.RoadMap([], [{'lat': stop_lat, 'lon': stop_lon, 'bearing': 80.0, 'note': 'bend'}])
  stop, _ = rm.stops_ahead(lat0, lon0, 0.0)
  assert stop is None  # straight ahead along our heading: the bend hides it
  stop, _ = rm.stops_ahead(lat0, lon0, 0.0, model_xy=path)
  assert stop is not None and abs(stop.dist - (40.0 + 60.0 * math.pi / 2)) < 8.0  # ~134 m along the road


def test_rough_bearing_ok_on_a_mapped_road_but_still_picks_the_direction():
  lat0, lon0 = 45.0, -93.0
  rm = ms.RoadMap([], [])
  rm.my_stops = [{'lat': 0, 'lon': 0, 'bearing': 0.0}]
  path = [(lat0, lon0, 0.0), (lat0 + 200 / ms.M_PER_DEG_LAT, lon0, 200.0)]  # road heading north
  for saved, found in ((0.0, True), (55.0, True), (85.0, False), (180.0, False)):
    rm.my_stops = [{'lat': lat0 + 100 / ms.M_PER_DEG_LAT, 'lon': lon0, 'bearing': saved, 'note': ''}]
    assert (rm._my_stop_on(path, 300.0, ms.MY_STOP_ANGLE_ROAD) is not None) == found, saved


def test_fetch_tile_falls_back_to_another_server_and_reports_every_error():
  import json as _json
  import pytest
  osm = {'elements': [{'type': 'node', 'id': 1, 'lat': 45.0, 'lon': -93.0, 'tags': {'highway': 'stop'}},
                      {'type': 'node', 'id': 2, 'lat': 45.001, 'lon': -93.0},
                      {'type': 'way', 'id': 9, 'nodes': [1, 2], 'tags': {'highway': 'residential'}}]}
  calls = []

  def post(url, data, timeout, headers):
    calls.append(url)
    assert 'User-Agent' in headers and 'way["highway"' in data['data']
    return (429, 'rate limited') if 'overpass-api.de' in url else (200, _json.dumps(osm))
  data = ms.fetch_tile((2250, -4650), post=post)
  assert len(calls) == 2 and len(data['ways']) == 1 and data['stops']['1']['k'] == 'stop'

  def down(url, data, timeout, headers):
    raise ConnectionError("no route")
  with pytest.raises(OSError, match="overpass-api.de: ConnectionError.*kumi"):
    ms.fetch_tile((2250, -4650), post=down)


def test_tiles_near_the_new_stops():
  pts = [(45.006696, -93.017683), (45.009564, -93.001646)]
  tiles = ms.tiles_near(pts)
  assert (2250, -4651) in tiles and (2250, -4651) in tiles and len(set(tiles)) == len(tiles)


def _approach_hill(monkeypatch, v0, stop_dist, grade):
  """Like _approach, on a slope (grade < 0 downhill). The car gets what's asked for only partly at first: the
  controller's correction for the slope builds up over ~2 s, so downhill it slows less than asked meanwhile."""
  import math
  a, clock = _assist(monkeypatch, {'stop_dist': stop_dist, 'stop_sure': True})
  pitch = math.atan(grade)
  push = -sla.G * math.sin(pitch)  # downhill > 0
  v, odo, out, comp = v0, 0.0, [], 0.0
  while stop_dist - odo > sla.MAP_MARGIN and v > 0.5:
    clock[0] += 0.05
    a._update_map(v, now=clock[0])
    sm = dict(_sm(*_cruise(v)), carControl=SimpleNamespace(orientationNED=[0.0, pitch, 0.0]))
    acc = a.update(sm, v, 0.0)
    comp += (push - comp) * 0.05 / 2.0 if acc < -0.01 else -comp * 0.05 / 2.0
    out.append((stop_dist - odo, v, acc))
    odo += v * 0.05
    v = max(v + (acc + push - comp) * 0.05, 0.0)
  return out, a


def test_downhill_starts_sooner_and_brakes_steadier(monkeypatch):
  flat, _ = _approach_hill(monkeypatch, 13.4, 220.0, 0.0)
  hill, a = _approach_hill(monkeypatch, 13.4, 220.0, -0.09)  # 9 % down
  assert 0.8 < a.downhill < 0.95

  def first(prof, cond):
    return next(p for p in prof if cond(p[2]))
  # lifts off and starts braking steadily further from the sign
  assert first(hill, lambda x: x < -0.05)[0] > first(flat, lambda x: x < -0.05)[0] + 20.0
  assert first(hill, lambda x: x < sla.MAP_COAST_A - 0.05)[0] > first(flat, lambda x: x < sla.MAP_COAST_A - 0.05)[0] + 20.0
  # and still gets down to the hand-over speed before the stop, without braking hard
  end_dist, end_v, _ = hill[-1]
  assert end_v < sla.DOWNHILL_TARGET_MAX + 1.0 and end_dist <= sla.MAP_MARGIN + sla.DOWNHILL_MARGIN + 1.0
  assert min(p[2] for p in hill) > -1.3


def test_uphill_and_flat_unchanged(monkeypatch):
  flat, a0 = _approach_hill(monkeypatch, 13.4, 220.0, 0.0)
  up, a1 = _approach_hill(monkeypatch, 13.4, 220.0, 0.08)
  assert a0.downhill == 0.0 and a1.downhill == 0.0
  assert [round(p[2], 3) for p in flat[:200]] == [round(p[2], 3) for p in _approach(monkeypatch, 13.4, 220.0)[:200]]


def test_learned_light_ahead_is_reported():
  lat0, lon0 = 45.0, -93.0
  light = {'lat': lat0 + 60 / ms.M_PER_DEG_LAT, 'lon': lon0, 'bearing': 0.0, 'note': 'learned'}
  rm = ms.RoadMap([], [], [light])
  stop, _ = rm.stops_ahead(lat0, lon0, 0.0)
  assert stop is None and rm.light is not None and abs(rm.light.dist - 60) < 1.0
  rm.stops_ahead(lat0, lon0, 180.0)
  assert rm.light is None  # driving away from it


def _red_light_run(monkeypatch, light_dist, model_stop=100.0):
  """30 mph; the model plans a steady stop for a red light `model_stop` m ahead. Returns where we stop."""
  status = {'stop_dist': None, 'stop_sure': False}
  if light_dist is not None:
    status['light_dist'] = light_dist
  a, clock = _assist(monkeypatch, status)
  v, odo = 13.4, 0.0
  for _ in range(1200):
    clock[0] += 0.05
    a._update_map(v, now=clock[0])
    left = max(model_stop - odo, 0.1)
    a_req = v * v / (2.0 * left)  # the model's own steady stop
    plan_v = np.maximum(v - a_req * T, 0.0)
    plan_x = np.minimum(v * T - 0.5 * a_req * T * T, left)
    plan_x[plan_v == 0.0] = left
    acc = a.update(_sm(plan_v, plan_x, T), v, -a_req)
    odo += v * 0.05
    v = max(v + acc * 0.05, 0.0)
    if v == 0.0:
      break
  return odo


def test_red_light_stops_at_your_line_never_past_the_model(monkeypatch):
  plain = _red_light_run(monkeypatch, None)
  yours = _red_light_run(monkeypatch, 98.0)  # you stood 2 m before the model's point
  short = _red_light_run(monkeypatch, 90.0)  # your line 10 m before it (the model was stopping on the crosswalk)
  far = _red_light_run(monkeypatch, 115.0)  # a line past the model's stop: the model wins
  assert 96.0 < yours < 98.0  # at your line
  assert 88.5 < short < 90.0
  assert far <= plain + 0.5  # never past the model's own point


def test_green_light_lets_go_of_your_line(monkeypatch):
  a, clock = _assist(monkeypatch, {'stop_dist': None, 'stop_sure': False, 'light_dist': 90.0})
  v, odo, green = 13.4, 0.0, False
  for _ in range(1200):
    clock[0] += 0.05
    a._update_map(v, now=clock[0])
    green = green or odo > 70.0  # it turns green 20 m before the line
    if green:
      plan_v = np.minimum(v + 1.0 * T, 13.4)
      plan_x = np.cumsum(np.r_[0.0, np.diff(T) * plan_v[:-1]])
      a_model = 1.0
    else:
      left = max(100.0 - odo, 0.1)
      a_model = -v * v / (2.0 * left)
      plan_v = np.maximum(v + a_model * T, 0.0)
      plan_x = np.minimum(v * T + 0.5 * a_model * T * T, left)
    acc = a.update(_sm(plan_v, plan_x, T), v, a_model)
    odo += v * 0.05
    v = max(v + acc * 0.05, 0.0)
    if odo > 120.0:
      break
  assert odo > 120.0 and v > 3.0  # drove through on green, no stop at the learned line
  assert a.sign_stop_at is None


def _own_stop_downhill(monkeypatch, grade, v0=11.5, stop=123.0):
  """26 mph, your own stop 123 m ahead, down a steep hill. The model plans a rolling stop at
  the sign; the car's controller holds the slope out within ~1 s (as in that log). Returns (speeds at marks, where
  it stopped relative to the mark, firmest braking)."""
  import math
  a, clock = _assist(monkeypatch, {'stop_dist': stop, 'stop_sure': True, 'node': 'mine:Cedar Rd'})
  pitch = math.atan(grade)
  push = -sla.G * math.sin(pitch)
  v, odo, comp, marks, peak = v0, 0.0, 0.0, {}, 0.0
  for _ in range(4000):
    rem = stop - odo
    vs = np.maximum(np.minimum(v, 1.5 + 0.6 * np.abs(v * T - rem)), 0.0)
    x = np.concatenate([[0.0], np.cumsum(np.diff(T) * (vs[1:] + vs[:-1]) / 2)])
    clock[0] += 0.05
    a._update_map(v, now=clock[0])
    sm = dict(_sm(vs, x, T), carControl=SimpleNamespace(orientationNED=[0.0, pitch, 0.0]))
    acc = a.update(sm, v, min(0.0, float(vs[2] - v)))
    peak = min(peak, acc)
    comp += (push - comp) * 0.05 / 0.7
    for m in (35, 29, 25):
      if rem <= m and m not in marks:
        marks[m] = v
    odo += v * 0.05
    v = max(v + (acc + push - comp) * 0.05, 0.0)
    if v == 0.0 or rem < -5.0:
      break
  return marks, stop - odo, -peak


def test_steep_downhill_own_stop_arrives_slow_and_stops_at_the_mark(monkeypatch):
  marks, short, firmest = _own_stop_downhill(monkeypatch, -0.13)
  assert marks[35] < 12.2 / 2.237 and marks[25] < 10.2 / 2.237  # 12.7 mph at 35 m felt too fast on a test drive
  assert 0.5 < short < 4.5  # stopped just before the mark, not past it, not crawling to a halt far short
  assert firmest < 1.2
  flat_marks, flat_short, _ = _own_stop_downhill(monkeypatch, 0.0)
  assert 0.5 < flat_short < 4.5 and flat_marks[35] > marks[35]  # on the flat it carries more speed, as before


def test_hold_spot_found_ahead_with_its_length(tmp_path):
  p = tmp_path / 'holds.json'
  ms.add_my_hold(45.0 + 120 / ms.M_PER_DEG_LAT, -93.0, 0.0, 'left onto Elm St', before=200.0, path=p)
  holds = ms.load_my_holds(p)
  rm = ms.RoadMap([], [], [], holds)
  rm.stops_ahead(45.0, -93.0, 0.0)
  assert rm.hold is not None and abs(rm.hold.dist - 120) < 1.0 and rm.hold_before == 200.0
  rm.stops_ahead(45.0, -93.0, 180.0)
  assert rm.hold is None  # going the other way
  assert ms.load_my_holds(tmp_path / 'none.json') == []


def _hold_run(monkeypatch, hold_dist, model_a, steps=400, before=150.0, v0=12.0, max_mph=None):
  """The model asks for model_a (e.g. +0.4 up a hill). Returns [(distance to the hold spot, speed, output)]."""
  status = {'stop_dist': None, 'stop_sure': False, 'hold_dist': hold_dist, 'hold_before': before, 'hold_max_mph': max_mph}
  a, clock = _assist(monkeypatch, status)
  v, odo, out = v0, 0.0, []
  for _ in range(steps):
    clock[0] += 0.05
    a._update_map(v, now=clock[0])
    acc = a.update(_sm(*_cruise(v)), v, model_a)
    out.append((hold_dist - odo, v, acc))
    odo += v * 0.05
    v = max(v + acc * 0.05, 0.0)
  return out


def test_hold_spot_keeps_the_speed_up_the_hill(monkeypatch):
  prof = _hold_run(monkeypatch, 140.0, 0.4)  # the model wanted +0.4 up a 19 % hill on a test drive
  inside = [p for p in prof if 1.5 < p[0] <= 134.0]  # after the gentle ramp-in (0.8 m/s3), up to the point
  assert inside and max(p[2] for p in inside) <= 1e-6  # no speeding up in the hold
  assert max(p[1] for p in inside) < 12.0 + 0.3  # speed held (~27 mph), not 28-31
  after = [p for p in prof if p[0] < -10.0]
  assert after and after[-1][2] > 0.35  # past the point: the model's +0.4 again (eased back in)


def test_hold_spot_lets_the_model_slow_down(monkeypatch):
  prof = _hold_run(monkeypatch, 140.0, -0.8, steps=200)  # the model slows for the turn: never held back
  assert all(abs(p[2] + 0.8) < 1e-6 for p in prof)


def test_hold_spot_far_ahead_does_nothing(monkeypatch):
  prof = _hold_run(monkeypatch, 400.0, 0.4, steps=100)  # 400 m away, held only the last 150 m
  assert all(abs(p[2] - 0.4) < 1e-6 for p in prof)


def test_hold_spot_with_a_top_speed_eases_down_before_the_curve(monkeypatch):
  prof = _hold_run(monkeypatch, 300.0, 0.4, steps=700, v0=26 / 2.237, max_mph=20.0)  # 26 mph, 20 mph up the curve
  at_zone = next(p for p in prof if p[0] <= 150.0)
  assert at_zone[1] * 2.237 < 21.0  # down to ~20 mph by the start of the hold
  inside = [p for p in prof if 1.5 < p[0] <= 145.0]
  assert max(p[1] for p in inside) * 2.237 < 21.0 and max(p[2] for p in inside) <= 1e-6
  assert min(p[2] for p in prof) > -1.25  # gently
  first = next(p for p in prof if p[2] < -0.05)
  assert first[0] > 160.0  # started easing off before the zone


def test_hold_spot_top_speed_does_nothing_when_already_slower(monkeypatch):
  prof = _hold_run(monkeypatch, 300.0, 0.0, steps=200, v0=15 / 2.237, max_mph=20.0)
  assert all(abs(p[2]) < 1e-6 for p in prof if p[0] > 150.0)


def test_hold_with_top_speed_saved_and_listed(tmp_path):
  p = tmp_path / 'holds.json'
  ms.add_my_hold(45.0, -93.0, 320.0, 'left onto Elm St', before=150.0, max_mph=20.0, path=p)
  rm = ms.RoadMap([], [], [], ms.load_my_holds(p))
  rm.stops_ahead(45.0 - 100 / ms.M_PER_DEG_LAT * 0.766, -93.0 + 100 / (ms.M_PER_DEG_LON * 0.7071) * 0.643, 320.0)
  assert rm.hold is not None and rm.hold_max_mph == 20.0


def test_slow_downhill_approach_doesnt_crawl(monkeypatch):
  """13 mph, your stop 75 m ahead, 11 % down: on a test drive the car was at 6 mph 29 m out and the driver gassed it."""
  marks, short, firmest = _own_stop_downhill(monkeypatch, -0.11, v0=5.8, stop=75.0)
  assert marks[29] > 8.0 / 2.237  # rolling in, not crawling
  assert 0.5 < short < 4.5 and firmest < 1.2


def _walk_track(pts_xy, lat0=45.0, lon0=-93.0, step=8.0):
  """GPS fixes every `step` m along a polyline of (east m, north m) points; yields (lat, lon, bearing)."""
  import math
  for (x0, y0), (x1, y1) in zip(pts_xy[:-1], pts_xy[1:], strict=True):
    seg = math.hypot(x1 - x0, y1 - y0)
    brg = math.degrees(math.atan2(x1 - x0, y1 - y0)) % 360
    for k in range(int(seg // step)):
      x, y = x0 + (x1 - x0) * k * step / seg, y0 + (y1 - y0) * k * step / seg
      yield lat0 + y / ms.M_PER_DEG_LAT, lon0 + x / (ms.M_PER_DEG_LON * math.cos(math.radians(lat0))), brg


def test_hold_zone_from_a_start_point_along_a_winding_road(tmp_path):
  import math
  # a winding 400 m: south-west, west, north-west, then the point; a side street branches off halfway
  route = [(0, 0), (-150, -120), (-300, -110), (-380, -20)]
  def ll(x, y):
    return 45.0 + y / ms.M_PER_DEG_LAT, -93.0 + x / (ms.M_PER_DEG_LON * math.cos(math.radians(45.0)))
  end, start = ll(*route[-1]), ll(*route[0])
  p = tmp_path / 'holds.json'
  ms.add_my_hold(*end, 320.0, 'left onto Elm St', max_mph=None, start=[*start, 231.0], path=p)
  z = ms.HoldZones(ms.load_my_holds(p))
  states = [z.update(lat, lon, brg) for lat, lon, brg in _walk_track(route)]
  assert states[0] is not None and states[0][1] > 300  # on from the start point
  assert all(s is not None for s in states[:-2])  # all the way along, bends and all
  assert z.update(*end, 320.0) is None  # at the point: over
  # driving the other way past the start doesn't start it; nor does a side street
  z2 = ms.HoldZones(ms.load_my_holds(p))
  assert z2.update(*start, 51.0) is None
  states = [z2.update(lat, lon, brg) for lat, lon, brg in _walk_track([(0, 0), (-150, -120), (-150, -400)])]
  assert states[0] is not None and states[-1] is None  # turned off down the side street: over


def test_hold_zone_holds_the_speed_in_the_assist(monkeypatch):
  status = {'stop_dist': None, 'stop_sure': False, 'hold_dist': 390.0, 'hold_before': 391.0, 'hold_zone': True,
            'hold_max_mph': None}
  a, clock = _assist(monkeypatch, status)
  v, out = 13 / 2.237, []
  for _ in range(600):  # 30 s
    clock[0] += 0.05
    a._update_map(v, now=clock[0])
    acc = a.update(_sm(*_cruise(v)), v, 0.4)  # the model wants to speed up, like that drive (to 28 mph)
    out.append(acc)
    v = max(v + acc * 0.05, 0.0)
  assert max(out[20:]) <= 1e-6 and v * 2.237 < 13.5  # held ~13 mph the whole way


def test_hold_zone_with_a_top_speed_settles_there(monkeypatch):
  status = {'stop_dist': None, 'stop_sure': False, 'hold_dist': 390.0, 'hold_before': 391.0, 'hold_zone': True,
            'hold_max_mph': 13.0}
  a, clock = _assist(monkeypatch, status)
  v, out = 10 / 2.237, []  # it starts mid-turn at 10 mph
  for _ in range(600):
    clock[0] += 0.05
    a._update_map(v, now=clock[0])
    acc = a.update(_sm(*_cruise(v)), v, 0.6)  # the model wants to speed up hard
    out.append((v, acc))
    v = max(v + acc * 0.05, 0.0)
  assert max(acc for _, acc in out[20:]) <= sla.HOLD_CATCH_UP + 1e-6  # gently
  assert 12.0 < v * 2.237 < 13.6 and max(x for x, _ in out) * 2.237 < 13.6  # up to 13 mph, never past it


def _arc_path(bend_at=150.0, radius=30.0, turn_deg=90.0, after=150.0, step=5.0):
  """The walked road path [(lat, lon, along)]: straight north `bend_at` m, a bend of `radius` m, then straight on."""
  import math
  pts, x, y, h, along = [], 0.0, 0.0, 0.0, 0.0
  def add():
    pts.append((LAT0 + y / ms.M_PER_DEG_LAT, LON0 + x / (ms.M_PER_DEG_LON * math.cos(math.radians(LAT0))), along))
  add()
  for seg_len, dh in ((bend_at, 0.0), (radius * math.radians(turn_deg), math.radians(turn_deg)), (after, 0.0)):
    n = max(int(seg_len / step), 1)
    for _ in range(n):
      h += dh / n
      x += math.sin(h) * seg_len / n
      y += math.cos(h) * seg_len / n
      along += seg_len / n
      add()
  return pts


def test_curve_ahead_finds_the_bend_on_the_map_road():
  c = ms.curve_ahead(_arc_path(150.0, 30.0), v_ref=11.6)
  assert c is not None and 140.0 < c[0] < 200.0 and 20.0 < c[1] < 45.0
  assert ms.curve_ahead(_arc_path(150.0, 400.0, 20.0), v_ref=11.6) is None  # a sweeper that 26 mph takes easily
  assert ms.curve_ahead(_arc_path(150.0, 30.0, 0.0), v_ref=11.6) is None  # straight


def _curve_assist(monkeypatch, status):
  monkeypatch.setattr(sla, "Params", lambda: SimpleNamespace(
    get_bool=lambda k: k in ("StopLineAssist", "MapStopSigns", "CurveSpeedLimit")))
  clock = [1000.0]
  monkeypatch.setattr(sla, "read_map_stop", lambda now: None if status is None else dict(status, time=1000.0))
  return sla.StopLineAssist(0.05), clock


def test_eases_off_for_a_bend_the_map_sees_over_a_crest(monkeypatch):
  # 26 mph, a 30 m-radius bend 150 m ahead that the model can't see yet (straight model path)
  a, clock = _curve_assist(monkeypatch, {'stop_dist': None, 'stop_sure': False, 'curve_dist': 150.0, 'curve_radius': 30.0})
  v, odo, out = 26 / 2.237, 0.0, []
  while odo < 150.0:
    clock[0] += 0.05
    a._update_map(v, now=clock[0])
    acc = a.update(_sm(*_cruise(v)), v, 0.3)  # the model wants a little more speed, like on that hill
    out.append((150.0 - odo, v, acc))
    odo += v * 0.05
    v = max(v + acc * 0.05, 0.0)
  v_ok = (sla.CURVE_LAT_ACCEL * 30.0) ** 0.5
  assert v < v_ok + 0.4  # into the bend at ~15 mph, sideways force ~1.5 m/s2
  assert min(p[2] for p in out) > -0.8  # eased off gently from far out, no hard braking
  first = next(p for p in out if p[2] < 0.0)
  assert first[0] > 60.0


def test_curve_from_the_model_path_without_the_map(monkeypatch):
  a, clock = _curve_assist(monkeypatch, None)
  v = 26 / 2.237
  vp = np.full_like(T, v)
  yr = np.where((T > 2.0) & (T < 4.0), v / 30.0, 0.0)  # a 30 m bend 2-4 s ahead
  model = SimpleNamespace(velocity=SimpleNamespace(x=list(vp), t=list(T)), position=SimpleNamespace(x=list(v * T)),
                          orientationRate=SimpleNamespace(z=list(yr)))
  sm = dict(_sm(*_cruise(v)), modelV2=model)
  out = None
  for _ in range(40):
    clock[0] += 0.05
    out = a.update(sm, v, 0.3)
  assert out < -0.5  # easing off for it


def test_no_curve_slowdown_on_straights_or_at_freeway_speed(monkeypatch):
  a, clock = _curve_assist(monkeypatch, {'stop_dist': None, 'stop_sure': False, 'curve_dist': 150.0, 'curve_radius': 30.0})
  out = []
  for _ in range(60):
    clock[0] += 0.05
    a._update_map(29.0, now=clock[0])
    out.append(a.update(_sm(*_cruise(29.0)), 29.0, 0.2))  # 65 mph: left alone
  assert all(abs(o - 0.2) < 1e-6 for o in out)
  a, clock = _curve_assist(monkeypatch, {'stop_dist': None, 'stop_sure': False})
  out = []
  for _ in range(60):
    clock[0] += 0.05
    a._update_map(11.6, now=clock[0])
    out.append(a.update(_sm(*_cruise(11.6)), 11.6, 0.2))  # no bend: nothing
  assert all(abs(o - 0.2) < 1e-6 for o in out)


def test_slow_approach_to_your_stop_doesnt_dawdle(monkeypatch):
  """15 mph, your stop 96 m ahead down a 10 % hill: on a test drive the car lifted off 70 m out and took 20 s to stop
  (cars behind). Now it keeps going and makes one steady stop, like the driver (~1 m/s2 from ~22-28 m)."""
  import math
  for grade in (-0.11, 0.0):
    a, clock = _assist(monkeypatch, {'stop_dist': 96.0, 'stop_sure': True, 'node': 'mine:Cedar Rd'})
    pitch = math.atan(grade)
    v, odo, tm, t70, at35, peak = 6.7, 0.0, 0.0, None, None, 0.0
    for _ in range(4000):
      rem = 96.0 - odo
      vs = np.maximum(np.minimum(v, 1.5 + 0.6 * np.abs(v * T - rem)), 0.0)
      x = np.concatenate([[0.0], np.cumsum(np.diff(T) * (vs[1:] + vs[:-1]) / 2)])
      clock[0] += 0.05
      a._update_map(v, now=clock[0])
      sm = dict(_sm(vs, x, T), carControl=SimpleNamespace(orientationNED=[0.0, pitch, 0.0]))
      acc = a.update(sm, v, min(0.0, float(vs[2] - v)))
      peak = min(peak, acc)
      if t70 is None and rem <= 70.0:
        t70 = tm
      if at35 is None and rem <= 35.0:
        at35 = v
      odo += v * 0.05
      v = max(v + acc * 0.05, 0.0)
      tm += 0.05
      if v == 0.0 or rem < -5.0:
        break
    assert tm - t70 < 16.5, grade  # was ~20 s
    assert at35 * 2.237 > 13.0 and 0.5 < 96.0 - odo < 4.5 and peak > -1.2, grade
