"""Stop signs (and traffic signals) ahead on our road, from OpenStreetMap.

Why: in Experimental Mode the driving model often plans a rolling stop at a stop sign, and stop_line_assist only turns
that into a full stop when the car's Traffic Sign Recognition confirms a stop sign. On 2026-12-01 (route 0000002d,
11:31-11:33) the car's TSR never reported one (5,014 messages, all other codes) and the driver had to brake at two stop
signs, at up to -4.1 m/s2. A mapped stop sign on our road confirms it instead, and lets us start slowing earlier.

Data: OSM nodes highway=stop / highway=traffic_signals and the roads (ways) they sit on, fetched per tile (0.02 deg,
~2 km) from the Overpass API by map_stopsd and cached on disk; a tile is fetched once (refreshed after a month), so
known roads work offline.

Which stops are ours ("sure"); anything unclear is left out, since a wrong stop would brake for nothing:
- the node has stop=all (all-way stop), or a direction=forward/backward tag that matches our direction on that way
- or it's an approach node (on one road only) with an intersection just after it in our direction
- or it's on the intersection node itself, with no direction, and every crossing road is a bigger road class than ours
  (a side street meeting a main road: the stop is the side street's). Otherwise (we might be the main road) it's
  ambiguous and ignored.
Signals are reported (distance only), never braked for here: the map can't say whether the light is red.

Your own stops (MY_STOPS_PATH, added with `python -m openpilot.selfdrive.controls.lib.map_stops add LAT LON BEARING`):
for signs OSM is missing, or has in a way we can't tell is ours (e.g. on the intersection node of two equal roads). Each
is a point and the compass direction you're driving when you have to stop there; it counts when it's on the road ahead
(within MY_STOP_WIDTH of it) and we're heading that way (within MY_STOP_ANGLE).
"""
import json
import math
import time
from dataclasses import dataclass
from pathlib import Path

import numpy as np

TILE_DEG = 0.02
TILE_MAX_AGE = 30 * 86400  # s: refetch a tile after a month
CACHE_DIR = Path('/data/media/0/osm_stops')
MAP_STOP_PATH = '/dev/shm/map_stop.json'  # map_stopsd -> stop_line_assist
MY_STOPS_PATH = CACHE_DIR / 'my_stops.json'  # [{"lat", "lon", "bearing", "note"}, ...]
MY_LIGHTS_PATH = CACHE_DIR / 'my_lights.json'  # traffic lights you've waited at (learned): where you stand at the line
MY_HOLDS_PATH = CACHE_DIR / 'my_holds.json'  # hold-speed spots: no speeding up for `before` m up to the point (a hill
#                                              before a turn): [{"lat", "lon", "bearing", "note", "before"}]
HOLD_BEFORE = 150.0  # m: default length of a hold
MY_STOP_WIDTH = 15.0  # m either side of the road ahead
MY_STOP_ANGLE = 45.0  # deg between our heading there and the stop's bearing (no road from the map: straight or model path)
MY_STOP_ANGLE_ROAD = 60.0  # on a road from the map: a rough bearing is fine, but a cross street (90 deg) never matches
MODEL_MIN_SPAN = 20.0  # m: a model path shorter than this isn't used
OVERPASS_URL = 'https://overpass-api.de/api/interpreter'
OVERPASS_MIRRORS = (OVERPASS_URL, 'https://overpass.private.coffee/api/interpreter',
                    'https://overpass.kumi.systems/api/interpreter')  # tried in turn when one refuses or is down
USER_AGENT = 'openpilot-fork map_stopsd (stop signs, cached per tile)'
ROAD_RANK = {  # bigger number: bigger road
  'motorway': 9, 'trunk': 8, 'primary': 7, 'secondary': 6, 'tertiary': 5, 'unclassified': 3, 'residential': 3,
  'living_street': 2, 'service': 1,
  'motorway_link': 8, 'trunk_link': 7, 'primary_link': 6, 'secondary_link': 5, 'tertiary_link': 4,
}
MATCH_DIST = 20.0  # m: our position must be this close to the road
MATCH_ANGLE = 35.0  # deg: our heading within this of the road's
CONTINUE_ANGLE = 35.0  # deg: at the end of a road, continue onto one going this straight
LOOKAHEAD = 300.0  # m
APPROACH_GAP = 35.0  # m: an approach stop node is ours if an intersection follows within this
M_PER_DEG_LAT = 110_540.0
M_PER_DEG_LON = 111_320.0


def tile_of(lat: float, lon: float) -> tuple[int, int]:
  return math.floor(lat / TILE_DEG), math.floor(lon / TILE_DEG)


def tile_bbox(tile: tuple[int, int]) -> tuple[float, float, float, float]:
  """(south, west, north, east)"""
  return tile[0] * TILE_DEG, tile[1] * TILE_DEG, (tile[0] + 1) * TILE_DEG, (tile[1] + 1) * TILE_DEG


def overpass_query(tile: tuple[int, int]) -> str:
  s, w, n, e = tile_bbox(tile)
  roads = '|'.join(ROAD_RANK)
  return (f'[out:json][timeout:60];way["highway"~"^({roads})$"]({s:.5f},{w:.5f},{n:.5f},{e:.5f});'
          '(._;>;);out body qt;')


def compact_tile(osm: dict) -> dict:
  """Overpass JSON -> what we keep: node coords, roads (rank, oneway, node ids) and the stop/signal nodes."""
  nodes, ways, stops = {}, [], {}
  for el in osm.get('elements', []):
    tags = el.get('tags', {})
    if el['type'] == 'node':
      nodes[str(el['id'])] = [round(el['lat'], 7), round(el['lon'], 7)]
      hw = tags.get('highway')
      if hw in ('stop', 'traffic_signals'):
        d = tags.get('direction') or tags.get('traffic_signals:direction')
        stops[str(el['id'])] = {'k': 'stop' if hw == 'stop' else 'signal',
                                'dir': d if d in ('forward', 'backward') else None,
                                'all': tags.get('stop') == 'all'}
    elif el['type'] == 'way':
      oneway = tags.get('oneway') in ('yes', 'true', '1') or tags.get('highway') == 'motorway' or \
        tags.get('junction') == 'roundabout'
      ways.append([ROAD_RANK.get(tags.get('highway'), 0), oneway, [str(n) for n in el.get('nodes', [])]])
  return {'fetched': time.time(), 'nodes': nodes, 'ways': ways, 'stops': stops}


def fetch_tile(tile: tuple[int, int], urls: tuple = OVERPASS_MIRRORS, timeout: float = 90.0, post=None) -> dict:
  """Download a tile's roads and stops (compacted). Tries each Overpass server in turn; raises with every server's
  error if none works. post(url, data, timeout, headers) -> (status, text) can be swapped in tests."""
  if post is None:
    import requests

    def post(url, data, timeout, headers):
      r = requests.post(url, data=data, timeout=timeout, headers=headers)
      return r.status_code, r.text
  errors = []
  for url in urls:
    try:
      status, text = post(url, {'data': overpass_query(tile)}, timeout, {'User-Agent': USER_AGENT})
      if status != 200:
        errors.append(f"{url.split('/')[2]}: HTTP {status} {text.strip()[:120]}")
        continue
      return compact_tile(json.loads(text))
    except Exception as e:
      errors.append(f"{url.split('/')[2]}: {type(e).__name__}: {str(e)[:160]}")
  raise OSError('; '.join(errors))


def tiles_near(points: list[tuple[float, float]], edge: float = 0.003) -> list[tuple[int, int]]:
  """The tiles the points are in, and the neighbouring ones when a point is within `edge` deg (~300 m) of one."""
  out: list[tuple[int, int]] = []
  for lat, lon in points:
    for dlat in (-edge, 0.0, edge):
      for dlon in (-edge, 0.0, edge):
        t = tile_of(lat + dlat, lon + dlon)
        if t not in out:
          out.append(t)
  return out


def load_tile(tile: tuple[int, int], cache_dir: Path = CACHE_DIR) -> dict | None:
  try:
    return json.loads((cache_dir / f"{tile[0]}_{tile[1]}.json").read_text())
  except (OSError, ValueError):
    return None


def save_tile(tile: tuple[int, int], data: dict, cache_dir: Path = CACHE_DIR) -> None:
  cache_dir.mkdir(parents=True, exist_ok=True)
  tmp = cache_dir / f"{tile[0]}_{tile[1]}.json.tmp"
  tmp.write_text(json.dumps(data, separators=(',', ':')))
  tmp.replace(cache_dir / f"{tile[0]}_{tile[1]}.json")


def tile_stale(data: dict | None, now: float | None = None) -> bool:
  return data is None or (now or time.time()) - float(data.get('fetched', 0)) > TILE_MAX_AGE


@dataclass
class StopAhead:
  dist: float  # m along our road
  node: str
  sure: bool


def load_my_stops(path: Path = MY_STOPS_PATH) -> list[dict]:
  try:
    stops = json.loads(Path(path).read_text())
    return [s for s in stops if all(k in s for k in ('lat', 'lon', 'bearing'))]
  except (OSError, ValueError, TypeError):
    return []


def load_my_holds(path: Path = MY_HOLDS_PATH) -> list[dict]:
  holds = load_my_stops(path)
  for h in holds:
    h['before'] = float(h.get('before', HOLD_BEFORE))
    h['max_mph'] = None if h.get('max_mph') is None else float(h['max_mph'])
    h['from'] = h.get('from')  # optional start point: [lat, lon, bearing]: held from passing it to the point
  return holds


def add_my_hold(lat: float, lon: float, bearing: float, note: str = '', before: float = HOLD_BEFORE,
                path: Path = MY_HOLDS_PATH, max_mph: float | None = None, start: list | None = None) -> list[dict]:
  holds = load_my_stops(path)
  holds.append({'lat': round(lat, 7), 'lon': round(lon, 7), 'bearing': round(bearing % 360, 1), 'note': note,
                'before': round(float(before), 1), 'max_mph': None if max_mph is None else round(float(max_mph), 1),
                'from': None if start is None else [round(start[0], 7), round(start[1], 7), round(start[2] % 360, 1)]})
  path.parent.mkdir(parents=True, exist_ok=True)
  tmp = Path(f"{path}.tmp")
  tmp.write_text(json.dumps(holds, indent=1))
  tmp.replace(path)
  return holds


ZONE_FROM_RADIUS = 25.0  # m: passing this close to a hold's start point, going its way, starts it
ZONE_END_RADIUS = 12.0  # m: this close to the hold's point ends it
ZONE_OFF_ROUTE = 60.0  # m: getting this much further from the point than we've been ends it (we turned off)
ZONE_ANGLE = 60.0  # deg


def _dist(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
  return math.hypot((lat2 - lat1) * M_PER_DEG_LAT, (lon2 - lon1) * M_PER_DEG_LON * math.cos(math.radians(lat1)))


class HoldZones:
  """Holds with a start point (add-hold --from): on from passing the start, going its way, until reaching the point,
  turning off the route, or passing the point. No looking ahead along the road needed, so it works on a long, winding
  stretch, with or without map tiles. update() once a second; returns (hold, metres to its point) or None."""

  def __init__(self, holds: list[dict]):
    self.holds = [h for h in holds if h.get('from')]
    self.active: dict | None = None
    self.closest = math.inf
    self.done: dict | None = None  # just finished: not started again until we've left its start

  def update(self, lat: float, lon: float, bearing: float | None):
    if self.done is not None:
      f = self.done['from']
      if _dist(lat, lon, f[0], f[1]) > 2 * ZONE_FROM_RADIUS:
        self.done = None
    if self.active is None:
      for h in self.holds:
        f = h['from']
        if h is self.done or bearing is None or _dist(lat, lon, f[0], f[1]) > ZONE_FROM_RADIUS:
          continue
        if abs((bearing - f[2] + 180.0) % 360.0 - 180.0) <= ZONE_ANGLE:
          self.active, self.closest = h, math.inf
          break
      if self.active is None:
        return None
    h = self.active
    d = _dist(lat, lon, h['lat'], h['lon'])
    self.closest = min(self.closest, d)
    if d <= ZONE_END_RADIUS or d > self.closest + ZONE_OFF_ROUTE:
      self.active, self.done = None, h
      return None
    return h, d


CURVE_WINDOW = 12.0  # m each side: bends measured over ~25 m, so a single kink in the map's line isn't a hairpin
CURVE_MIN_RADIUS = 8.0  # m: tighter than this is a corner/junction artifact, not a bend to drive


def curve_ahead(path: list, lat_accel: float = 1.5, v_ref: float = 13.0) -> tuple[float, float] | None:
  """The bend on the road ahead (the walked path: [(lat, lon, along m)]) that would need the most slowing from v_ref
  to keep sideways force under lat_accel: (metres ahead, radius m). None: no bend that needs slowing from v_ref."""
  if len(path) < 3:
    return None
  lat0 = path[0][0]
  xs = np.array([(p[1] - path[0][1]) * M_PER_DEG_LON * math.cos(math.radians(lat0)) for p in path])
  ys = np.array([(p[0] - lat0) * M_PER_DEG_LAT for p in path])
  along = np.array([p[2] for p in path], dtype=float)
  best, best_need = None, 0.0
  for i in range(1, len(path) - 1):
    j0 = int(np.searchsorted(along, along[i] - CURVE_WINDOW))
    j1 = min(int(np.searchsorted(along, along[i] + CURVE_WINDOW)), len(path) - 1)
    j0 = min(j0, i - 1)
    j1 = max(j1, i + 1)
    h0 = math.atan2(xs[i] - xs[j0], ys[i] - ys[j0])
    h1 = math.atan2(xs[j1] - xs[i], ys[j1] - ys[i])
    turn = abs((h1 - h0 + math.pi) % (2 * math.pi) - math.pi)
    arc = max((along[j1] - along[j0]) / 2.0, 0.5)  # the two chords' headings are half a window apart along the arc
    if turn < 1e-3:
      continue
    radius = max(arc / turn, CURVE_MIN_RADIUS)
    v_ok = math.sqrt(lat_accel * radius)
    need = (v_ref * v_ref - v_ok * v_ok) / (2.0 * max(along[i], 5.0))
    if v_ok < v_ref and need > best_need:
      best, best_need = (float(along[i]), float(radius)), need
  return best


def load_my_lights(path: Path = MY_LIGHTS_PATH) -> list[dict]:
  return load_my_stops(path)


def add_my_light(lat: float, lon: float, bearing: float, note: str = '', path: Path = MY_LIGHTS_PATH) -> list[dict]:
  return add_my_stop(lat, lon, bearing, note, path)


def add_my_stop(lat: float, lon: float, bearing: float, note: str = '', path: Path = MY_STOPS_PATH) -> list[dict]:
  stops = load_my_stops(path)
  stops.append({'lat': round(lat, 7), 'lon': round(lon, 7), 'bearing': round(bearing % 360, 1), 'note': note})
  Path(path).parent.mkdir(parents=True, exist_ok=True)
  tmp = Path(f"{path}.tmp")
  tmp.write_text(json.dumps(stops, indent=1))
  tmp.replace(path)
  return stops


def model_path(lat: float, lon: float, bearing: float, model_xy: list, lookahead: float = LOOKAHEAD) -> list | None:
  """The driving model's path ahead as [(lat, lon, distance along)], carried on straight past its end to `lookahead`.
  model_xy: [(x forward, y right) m] in the car's frame (modelV2.position). None if it's too short to use."""
  b = math.radians(bearing)
  cos_lat = M_PER_DEG_LON * math.cos(math.radians(lat))
  pts = [(0.0, 0.0)] + [(float(x), float(y)) for x, y in model_xy if x > 0.5]
  if len(pts) < 3 or pts[-1][0] < MODEL_MIN_SPAN:
    return None
  path, along = [], 0.0
  for i, (x, y) in enumerate(pts):
    if i:
      along += math.hypot(x - pts[i - 1][0], y - pts[i - 1][1])
    north, east = x * math.cos(b) - y * math.sin(b), x * math.sin(b) + y * math.cos(b)
    path.append((lat + north / M_PER_DEG_LAT, lon + east / cos_lat, along))
  if along < lookahead:  # past the model's end, straight on in its last direction
    (x0, y0), (x1, y1) = pts[-2], pts[-1]
    seg = math.hypot(x1 - x0, y1 - y0) or 1.0
    ux, uy = (x1 - x0) / seg, (y1 - y0) / seg
    rest = lookahead - along
    x, y = x1 + ux * rest, y1 + uy * rest
    north, east = x * math.cos(b) - y * math.sin(b), x * math.sin(b) + y * math.cos(b)
    path.append((lat + north / M_PER_DEG_LAT, lon + east / cos_lat, lookahead))
  return path


class RoadMap:
  """The roads and stops of the loaded tiles, merged, plus your own stops."""

  def __init__(self, tiles: list[dict], my_stops: list[dict] | None = None, my_lights: list[dict] | None = None,
               my_holds: list[dict] | None = None):
    self.my_stops = my_stops or []
    self.my_lights = my_lights or []
    self.my_holds = my_holds or []
    self.hold: StopAhead | None = None  # set by stops_ahead(): the nearest hold-speed spot ahead
    self.curve: tuple[float, float] | None = None  # set by stops_ahead(): (m ahead, radius m) of the bend that matters
    self.v_ref = 13.0  # m/s: our speed, set by map_stopsd before stops_ahead()
    self.hold_before: float | None = None
    self.hold_max_mph: float | None = None
    self.light: StopAhead | None = None  # set by stops_ahead(): the nearest of your learned lights ahead
    self.nodes: dict[str, list] = {}
    self.stops: dict[str, dict] = {}
    self.ways: list = []
    seen = set()
    for t in tiles:
      self.nodes.update(t['nodes'])
      self.stops.update(t['stops'])
      for w in t['ways']:
        key = (w[0], tuple(w[2]))
        if key not in seen:  # a road crossing a tile edge comes in both tiles
          seen.add(key)
          self.ways.append(w)
    self.node_ways: dict[str, list[int]] = {}
    for wi, w in enumerate(self.ways):
      for n in w[2]:
        self.node_ways.setdefault(n, []).append(wi)
    seg_a, seg_b, seg_w, seg_i = [], [], [], []
    for wi, w in enumerate(self.ways):
      ids = [n for n in w[2] if n in self.nodes]
      for i in range(len(ids) - 1):
        seg_a.append(self.nodes[ids[i]])
        seg_b.append(self.nodes[ids[i + 1]])
        seg_w.append(wi)
        seg_i.append(w[2].index(ids[i]))
    self.seg_a = np.array(seg_a, dtype=np.float64).reshape(-1, 2)
    self.seg_b = np.array(seg_b, dtype=np.float64).reshape(-1, 2)
    self.seg_w = np.array(seg_w, dtype=np.int64)
    self.seg_i = np.array(seg_i, dtype=np.int64)

  # local metres around a point
  @staticmethod
  def _xy(latlon, lat0: float, lon0: float) -> np.ndarray:
    ll = np.asarray(latlon, dtype=np.float64)
    return np.stack([(ll[..., 1] - lon0) * M_PER_DEG_LON * math.cos(math.radians(lat0)),
                     (ll[..., 0] - lat0) * M_PER_DEG_LAT], axis=-1)

  def _heading(self, a: str, b: str) -> float:
    """deg clockwise from north, node a -> b"""
    (la, lo), (lb, lob) = self.nodes[a], self.nodes[b]
    dx = (lob - lo) * M_PER_DEG_LON * math.cos(math.radians(la))
    dy = (lb - la) * M_PER_DEG_LAT
    return math.degrees(math.atan2(dx, dy)) % 360

  def _dist(self, a: str, b: str) -> float:
    (la, lo), (lb, lob) = self.nodes[a], self.nodes[b]
    return math.hypot((lob - lo) * M_PER_DEG_LON * math.cos(math.radians(la)), (lb - la) * M_PER_DEG_LAT)

  def match(self, lat: float, lon: float, bearing: float):
    """(way index, index of the segment's first node in that way, +1/-1 our direction along the way, metres from our
    position to the next node in our direction), or None."""
    if not len(self.seg_a):
      return None
    a, b = self._xy(self.seg_a, lat, lon), self._xy(self.seg_b, lat, lon)
    ab = b - a
    L2 = np.maximum((ab ** 2).sum(1), 1e-6)
    u = np.clip(-(a * ab).sum(1) / L2, 0.0, 1.0)  # projection of our position (the origin)
    proj = a + ab * u[:, None]
    d = np.hypot(proj[:, 0], proj[:, 1])
    head = np.degrees(np.arctan2(ab[:, 0], ab[:, 1])) % 360
    diff_fwd = np.abs((head - bearing + 180) % 360 - 180)
    diff_rev = 180 - diff_fwd
    best = None
    for k in np.nonzero(d < MATCH_DIST)[0]:
      oneway = self.ways[self.seg_w[k]][1]
      for direction, diff in ((1, diff_fwd[k]), (-1, diff_rev[k])):
        if diff > MATCH_ANGLE or (oneway and direction < 0):
          continue
        score = d[k] + 0.3 * diff
        if best is None or score < best[0]:
          L = math.sqrt(L2[k])
          to_next = L * (1 - u[k]) if direction > 0 else L * u[k]
          best = (score, int(self.seg_w[k]), int(self.seg_i[k]), direction, float(to_next))
    return None if best is None else best[1:]

  def _ours(self, node: str, wi: int, direction: int, rest: list[str]) -> bool:
    """Does the stop at `node` (met going `direction` along way `wi`) apply to us? `rest`: the next nodes ahead."""
    s = self.stops[node]
    if s['all']:
      return True
    if s['dir'] is not None:
      return (s['dir'] == 'forward') == (direction > 0)
    ways_here = self.node_ways.get(node, [])
    if len(ways_here) <= 1:  # approach node: ours if an intersection follows shortly
      d = 0.0
      prev = node
      for n in rest:
        if n not in self.nodes:
          break
        d += self._dist(prev, n)
        if d > APPROACH_GAP:
          break
        if len(self.node_ways.get(n, [])) > 1:
          return True
        prev = n
      return False
    ours = self.ways[wi][0]
    return all(self.ways[o][0] > ours for o in ways_here if o != wi)

  def stops_ahead(self, lat: float, lon: float, bearing: float, lookahead: float = LOOKAHEAD,
                  model_xy: list | None = None):
    """(first sure stop sign ahead, distance to the first traffic signal ahead) on our road, following it straight on
    through intersections. (None, None) when we can't place ourselves on a road.
    model_xy: the driving model's path ahead, [(x forward, y right) m]: used for your own stops when there's no road
    from the map, so a stop around a bend is found as early as on a mapped road."""
    m = self.match(lat, lon, bearing)
    if m is None:
      # no road to follow (tiles not downloaded yet, or off the map): your own stops still count, along the model's
      # path (it follows bends), else straight ahead along our heading
      path = model_path(lat, lon, bearing, model_xy, lookahead) if model_xy else None
      if path is None:
        b = math.radians(bearing)
        end = [lat + lookahead * math.cos(b) / M_PER_DEG_LAT,
               lon + lookahead * math.sin(b) / (M_PER_DEG_LON * math.cos(math.radians(lat)))]
        path = [(lat, lon, 0.0), (end[0], end[1], lookahead)]
      self.light = self._my_stop_on(path, lookahead, MY_STOP_ANGLE, self.my_lights)
      self._set_hold(path, lookahead, MY_STOP_ANGLE)
      self.curve = None  # no road shape from the map: the assist uses the model's path for curves
      return self._my_stop_on(path, lookahead, MY_STOP_ANGLE), None
    wi, i, direction, dist = m
    k = i if direction > 0 else i + 1  # we're heading from node k of way wi toward k + direction
    path = [(lat, lon, 0.0)]  # the road ahead: points and the distance along it
    stop, signal = self._walk(wi, k, direction, dist, lookahead, path)
    self.light = self._my_stop_on(path, lookahead, MY_STOP_ANGLE_ROAD, self.my_lights)
    self._set_hold(path, lookahead, MY_STOP_ANGLE_ROAD)
    self.curve = curve_ahead(path, v_ref=self.v_ref)
    mine = self._my_stop_on(path, lookahead, MY_STOP_ANGLE_ROAD)
    if mine is not None and (stop is None or mine.dist < stop.dist):
      stop = mine
    return stop, signal

  def _set_hold(self, path: list, lookahead: float, max_angle: float) -> None:
    self.hold = self._my_stop_on(path, lookahead, max_angle, [h for h in self.my_holds if not h.get('from')])
    self.hold_before = self.hold_max_mph = None
    if self.hold is not None:
      note = self.hold.node[5:]
      match = next((h for h in self.my_holds if h.get('note', '') == note), None)
      self.hold_before = float(match['before']) if match else HOLD_BEFORE
      self.hold_max_mph = match.get('max_mph') if match else None

  def _my_stop_on(self, path: list, lookahead: float, max_angle: float = MY_STOP_ANGLE,
                  points: list[dict] | None = None) -> StopAhead | None:
    """The nearest of your own stops (or `points`, e.g. your lights) on the road ahead (the walked path), going its way."""
    points = self.my_stops if points is None else points
    if not points or len(path) < 2:
      return None
    lat0, lon0 = path[0][0], path[0][1]
    pts = self._xy([[p[0], p[1]] for p in path], lat0, lon0)
    best = None
    for st in points:
      q = self._xy([st['lat'], st['lon']], lat0, lon0)
      for j in range(len(pts) - 1):
        a, b = pts[j], pts[j + 1]
        ab = b - a
        L = float(np.hypot(*ab))
        if L < 0.1:
          continue
        u = float(np.dot(q - a, ab)) / (L * L)
        if not (0.0 <= u <= 1.0):
          continue
        if float(np.hypot(*(a + ab * u - q))) > MY_STOP_WIDTH:
          continue
        heading = math.degrees(math.atan2(ab[0], ab[1])) % 360
        if abs((heading - st['bearing'] + 180) % 360 - 180) > max_angle:
          continue
        d = path[j][2] + u * (path[j + 1][2] - path[j][2])
        if d <= lookahead and (best is None or d < best.dist):
          best = StopAhead(d, f"mine:{st.get('note', '')}", True)
        break
    return best

  def _walk(self, wi, k, direction, dist, lookahead, path):
    stop: StopAhead | None = None
    signal: float | None = None
    visited = set()
    for road in range(8):  # roads followed
      visited.add(wi)
      ids = self.ways[wi][2]
      seq = ids[k + 1:] if direction > 0 else ids[:k][::-1]
      walked = [ids[k]]
      for j, n in enumerate(seq):
        if n not in self.nodes:
          break
        if len(walked) > 1 or road > 0:  # on the first road, `dist` already reaches the first node ahead
          dist += self._dist(walked[-1], n)
        walked.append(n)
        path.append((*self.nodes[n], dist))
        if dist > lookahead:
          return stop, signal
        if n in self.stops:
          if self.stops[n]['k'] == 'signal':
            signal = dist if signal is None else signal
          elif stop is None and self._ours(n, wi, direction, seq[j + 1:]):
            stop = StopAhead(dist, n, True)
        if stop is not None and signal is not None:
          return stop, signal
      if len(walked) < 2 or walked[-1] not in self.nodes or walked[-2] not in self.nodes:
        break
      # end of this road: carry on along the one going straightest
      end, heading = walked[-1], self._heading(walked[-2], walked[-1])
      nxt = None
      for wj in self.node_ways.get(end, []):
        if wj in visited:
          continue
        w_ids = self.ways[wj][2]
        ke = w_ids.index(end)
        for step in (1, -1):
          nb = ke + step
          if 0 <= nb < len(w_ids) and w_ids[nb] in self.nodes and not (self.ways[wj][1] and step < 0):
            diff = abs((self._heading(end, w_ids[nb]) - heading + 180) % 360 - 180)
            if diff < CONTINUE_ANGLE and (nxt is None or diff < nxt[0]):
              nxt = (diff, wj, ke, step)
      if nxt is None:
        break
      _, wi, k, direction = nxt
    return stop, signal


def write_status(stop: StopAhead | None, signal: float | None, path: str = MAP_STOP_PATH,
                 light: StopAhead | None = None, hold: StopAhead | None = None, hold_before: float | None = None,
                 hold_max_mph: float | None = None, hold_zone: bool = False,
                 curve: tuple[float, float] | None = None) -> None:
  data = {'time': time.monotonic(), 'stop_dist': None if stop is None else round(stop.dist, 1),
          'stop_sure': bool(stop and stop.sure), 'node': None if stop is None else stop.node,
          'signal_dist': None if signal is None else round(signal, 1),
          'light_dist': None if light is None else round(light.dist, 1),  # a light you've waited at: its line
          'hold_dist': None if hold is None else round(hold.dist, 1),  # a hold-speed spot ahead ...
          'hold_before': hold_before,  # ... held this many m before it ...
          'hold_max_mph': hold_max_mph,  # ... at most this fast (None: the speed you arrive with)
          'hold_zone': hold_zone,  # True: inside a hold with a start point (hold_dist: straight-line m to its point)
          'curve_dist': None if curve is None else round(curve[0], 1),  # the bend ahead on the map's road ...
          'curve_radius': None if curve is None else round(curve[1], 1)}  # ... and how tight
  tmp = f"{path}.tmp"
  try:
    with open(tmp, 'w') as f:
      json.dump(data, f)
    Path(tmp).replace(path)
  except OSError:
    pass


def read_status(now: float, path: str = MAP_STOP_PATH, stale: float = 2.5) -> dict | None:
  try:
    with open(path) as f:
      d = json.load(f)
    return d if now - float(d.get('time', 0)) < stale else None
  except (OSError, ValueError, TypeError):
    return None


if __name__ == "__main__":
  import argparse
  ap = argparse.ArgumentParser(description="Your own stop signs, for map stop signs (MapStopSigns).")
  sub = ap.add_subparsers(dest='cmd', required=True)
  add = sub.add_parser('add', help="add a stop sign")
  add.add_argument('lat', type=float)
  add.add_argument('lon', type=float)
  add.add_argument('bearing', type=float, help="compass direction you drive when you stop there: 0 N, 90 E, 180 S, 270 W")
  add.add_argument('note', nargs='?', default='')
  sub.add_parser('list', help="list them (numbered), and the stops being learned")
  pf = sub.add_parser('fetch', help="download the map tiles around your stops (or the given points) now")
  pf.add_argument('points', nargs='*', type=float, help="LAT LON [LAT LON ...]; default: all your stops")
  pf.add_argument('--force', action='store_true', help="download again even if cached")
  rm = sub.add_parser('remove', help="remove one of your stops by its number in the list")
  rm.add_argument('number', type=int)
  rml = sub.add_parser('remove-light', help="remove one of your learned lights by its number in the list")
  rml.add_argument('number', type=int)
  ah = sub.add_parser('add-hold', help="a hold-speed spot: no speeding up for BEFORE m up to it (e.g. a hill before a turn)")
  ah.add_argument('lat', type=float)
  ah.add_argument('lon', type=float)
  ah.add_argument('bearing', type=float, help="your heading when you get there (deg, 0 = north, 90 = east)")
  ah.add_argument('note', nargs='?', default='')
  ah.add_argument('--before', type=float, default=HOLD_BEFORE, help=f"m before the point (default {HOLD_BEFORE:.0f})")
  ah.add_argument('--max-mph', type=float, default=None, help="also ease down to this speed on the way in, and hold it")
  ah.add_argument('--from', dest='start', type=float, nargs=3, metavar=('LAT', 'LON', 'BEARING'), default=None,
                  help="hold from passing this point (going BEARING) all the way to the point: for a long, winding stretch")
  rmh = sub.add_parser('remove-hold', help="remove a hold-speed spot by its number in the list")
  rmh.add_argument('number', type=int)
  args = ap.parse_args()
  if args.cmd == 'add':
    add_my_stop(args.lat, args.lon, args.bearing, args.note)
  if args.cmd == 'fetch':
    if len(args.points) % 2:
      raise SystemExit("give points as LAT LON pairs")
    pts = list(zip(args.points[::2], args.points[1::2], strict=True)) or [(st['lat'], st['lon']) for st in load_my_stops()]
    if not pts:
      raise SystemExit("no stops yet: add some, or give LAT LON points")
    tiles = tiles_near(pts)
    print(f"{len(tiles)} tile(s) around {len(pts)} point(s), saved in {CACHE_DIR}")
    ok = 0
    for t in tiles:
      if not args.force and not tile_stale(load_tile(t)):
        print(f"  {t}: cached")
        ok += 1
        continue
      try:
        data = fetch_tile(t)
        save_tile(t, data)
        ok += 1
        n_stop = sum(1 for v in data['stops'].values() if v['k'] == 'stop')
        print(f"  {t}: {len(data['ways'])} roads, {n_stop} stop signs, {len(data['stops']) - n_stop} signals")
      except OSError as e:
        print(f"  {t}: FAILED: {e}")
      time.sleep(2.0)  # be gentle with the free servers
    print(f"{ok}/{len(tiles)} tiles ready" + ("" if ok == len(tiles) else ": paste the FAILED lines"))
    raise SystemExit(0 if ok == len(tiles) else 1)
  if args.cmd == 'add-hold':
    add_my_hold(args.lat, args.lon, args.bearing, args.note, args.before, max_mph=args.max_mph, start=args.start)
  if args.cmd in ('remove', 'remove-light', 'remove-hold'):
    path = {'remove': MY_STOPS_PATH, 'remove-light': MY_LIGHTS_PATH, 'remove-hold': MY_HOLDS_PATH}[args.cmd]
    stops = load_my_stops(path)
    if not 1 <= args.number <= len(stops):
      raise SystemExit(f"no {args.cmd.split('-')[-1]} {args.number}: there are {len(stops)}")
    gone = stops.pop(args.number - 1)
    tmp = Path(f"{path}.tmp")
    tmp.write_text(json.dumps(stops, indent=1))
    tmp.replace(path)
    print(f"removed {gone['lat']:.6f}, {gone['lon']:.6f}  heading {gone['bearing']:.0f} deg  {gone.get('note', '')}")
  for i, st in enumerate(load_my_stops(), 1):
    print(f"{i:3d}. {st['lat']:.6f}, {st['lon']:.6f}  heading {st['bearing']:.0f} deg  {st.get('note', '')}")
  from openpilot.selfdrive.controls.lib.stop_learner import CONFIRM_DRIVES, LEARNED_LIGHTS_PATH, load_candidates
  cands = load_candidates()
  if cands:
    print(f"stop signs being learned (seen on 1 drive, needs {CONFIRM_DRIVES}):")
    for c in cands:
      print(f"     {c['lat']:.6f}, {c['lon']:.6f}  heading {c['bearing']:.0f} deg")
  lights = load_my_lights()
  if lights:
    print("traffic lights (your line; remove-light N):")
    for i, st in enumerate(lights, 1):
      print(f"{i:3d}. {st['lat']:.6f}, {st['lon']:.6f}  heading {st['bearing']:.0f} deg  {st.get('note', '')}")
  holds = load_my_holds()
  if holds:
    print("hold-speed spots (remove-hold N):")
    for i, h in enumerate(holds, 1):
      cap = '' if h['max_mph'] is None else f" at most {h['max_mph']:.0f} mph"
      span = (f"held {h['before']:.0f} m before" if not h['from'] else
              f"held from {h['from'][0]:.6f}, {h['from'][1]:.6f} (heading {h['from'][2]:.0f})")
      where = f"{h['lat']:.6f}, {h['lon']:.6f}  heading {h['bearing']:.0f} deg, {span}{cap}"
      print(f"{i:3d}. {where}  {h.get('note', '')}")
  lcands = load_candidates(LEARNED_LIGHTS_PATH)
  if lcands:
    print(f"traffic lights being learned (needs {CONFIRM_DRIVES} drives):")
    for c in lcands:
      print(f"     {c['lat']:.6f}, {c['lon']:.6f}  heading {c['bearing']:.0f} deg")
