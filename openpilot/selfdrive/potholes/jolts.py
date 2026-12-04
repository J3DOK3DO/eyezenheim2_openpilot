"""Potholes from your own drives: sharp jolts the comma feels, with where they happened.

A pothole (or a bad patch, a raised manhole, a speed bump) hits the car as a short, sharp shake. The comma's
accelerometer (104 samples a second) feels it: JoltDetector takes out gravity and the slow parts of driving
(braking, speeding up, turning, hills) with a high-pass filter, and what's left spikes for a fraction of a second on a
hit. A spike of at least JOLT_MIN while moving is one jolt, written with the GPS position, heading and speed to
JOLTS_PATH (one JSON line each, kept on the comma).

One jolt can be anything (a dropped phone, a bump); a spot that jolts on several drives going the same way is a real
rough spot. `spots()` groups jolts within SPOT_RADIUS m and SPOT_HEADING degrees of each other and counts the drives.

  python -m openpilot.selfdrive.potholes.jolts list              # spots felt on 3+ drives, worst first
  python -m openpilot.selfdrive.potholes.jolts list --min-drives 1
  python -m openpilot.selfdrive.potholes.jolts export spots.kml  # for Google My Maps / Google Earth
  python -m openpilot.selfdrive.potholes.jolts clear             # start over

Speed bumps are told apart (classify): taken slowly, usually after slowing down, pushing the car up first; they're
warned about separately ("Speed bump ahead."). It never affects driving; it only writes files.

Warnings: spots felt on WARN_MIN_DRIVES+ drives are watched while driving. One WARN_AHEAD_S ahead on our road, going
our way, gets "Pothole ahead." from the narrator voice (potholed writes WARN_PATH, the narrator says it once). Spots
close together (GROUP_GAP_M) are one stretch: ROUGH_MIN or more gets "Rough road ahead." once, with the sign up until
we're past the last one; at most one warning every WARN_COOLDOWN_S. Driving right over a known pothole SMOOTH_PASSES
times in a row without a jolt clears it (PassWatcher / passed()).
"""
import argparse
import json
import math
import os
import time
from dataclasses import dataclass, field
from pathlib import Path

JOLTS_PATH = Path('/data/media/0/potholes/jolts.jsonl')
# where each drive started and ended (home, work, wherever you park): only for keeping those areas out of sharing
# (share.py). Never uploaded. The last position is saved every few seconds and becomes the end at the next start,
# so a power cut doesn't lose it.
ENDS_PATH = Path('/data/media/0/potholes/drive_ends.jsonl')
LAST_FIX_PATH = Path('/data/media/0/potholes/last_fix.json')
# spots you report yourself (`report LAT LON`): warned about from the next drive, no need to feel them twice. Shared
# (with SharePotholes) like felt spots: not near where you park, for 60 days from the report.
REPORTED_PATH = Path('/data/media/0/potholes/reported.jsonl')
# smooth passes: driving right over a known pothole SMOOTH_PASSES times in a row without a jolt clears it (fixed).
PASSES_PATH = Path('/data/media/0/potholes/smooth_passes.json')  # spot key -> smooth passes in a row
CLEARED_PATH = Path('/data/media/0/potholes/cleared.jsonl')  # other commas' spots we drove over smoothly: ignored
SMOOTH_PASSES = 3  # in a row: a pothole is often under one wheel only, so one clean pass can just be a miss
PASS_LATERAL_M = 4.0  # m from the spot, across: we drove right over it (not the next lane)
PASS_JOLT_M = 15.0  # m: a jolt this close to the spot while passing it means it's still there
APPROACH_S = 4.0  # s before a known pothole we watch for the driver steering around it
OFF_CENTER_M = 0.5  # m off the lane's center coming up to it: swung around it
CLEARED_DAYS = 60  # an ignored shared spot stays ignored this long (by then its own sharing has run out)
MAX_FILE_BYTES = 20_000_000  # ~100k jolts: past this the oldest half goes
HIGHPASS_TAU = 0.25  # s: slower than this (braking, turns, hills, gravity) isn't a jolt
JOLT_MIN = 4.5  # m/s^2 of shake to count (normal road texture stays under ~1.5; 3.0 caught joints and small bumps)
MIN_SPEED = 4.0  # m/s (~9 mph): no warnings slower than this
RECORD_MIN_SPEED = 2.5  # m/s (~6 mph): jolts slower than this (parking, a door, getting in) aren't counted; speed bumps
                        # are often crossed at 5-10 mph
GRAVITY_TAU = 2.0  # s: the slow average that says which way is up
VERT_MIN = 1.0  # m/s^2 up or down at the start of a jolt to say which way the car went first
REFRACTORY_S = 0.6  # s: one hit's ringing (and the rear wheels over the same hole) is one jolt
BUMP_MAX_SPEED = 9.0  # m/s (~20 mph): speed bumps are taken slower than this
BUMP_SLOWED = 1.5  # m/s: slowed down at least this much in the few seconds before: braking for a bump
BUMP_ONLY_SPEED = 6.0  # m/s (~13 mph): with nothing else known, this slow is a bump
SPOT_RADIUS = 12.0  # m: jolts this close are the same spot
SPOT_HEADING = 45.0  # degrees: and going the same way (the other side of the road is another lane)
EARTH_R = 6_371_000.0
WARN_PATH = '/dev/shm/pothole_ahead.json'
HOME_QUIET_M = 400.0  # m (a quarter mile) around every place a drive started or ended (home, work...): no jolts
                      # recorded and no warnings there. You know those streets, and the driveway, the garage and the
                      # neighborhood's speed bumps kept getting "Pothole ahead." Your own reports there still warn.
WARN_MIN_DRIVES = 3  # a spot is warned about once it's been felt on this many drives (2 warned about too many)
WARN_AHEAD_S = 5.0  # s before reaching it at freeway speed (~150 m at 65 mph)
WARN_AHEAD_STREET_S = 7.0  # s before it on surface streets (under STREET_SPEED): a bit earlier (~95 m at 30 mph)
STREET_SPEED = 20.0  # m/s (~45 mph)
WARN_MIN_M = 45.0  # m: never later than this
WARN_LATERAL_M = 10.0  # m off our line of travel: further is another road or the far lanes
WARN_HEADING = 30.0  # degrees between our heading and the spot's
WARN_REARM_M = 300.0  # m: past this (or behind us) a spot can warn again on the next approach
WARN_FRESH_S = 2.0  # s a warning note stays good for
GROUP_GAP_M = 80.0  # m: known spots on our road closer together than this are one stretch
ROUGH_MIN = 3  # spots in one stretch to call it a rough stretch ("Rough road ahead." once, not one per pothole)
WARN_COOLDOWN_S = 10.0  # s: at most one warning this often
WARN_OTHER_KIND_S = 2.5  # s after a warning about the other kind (a speed bump, then a pothole): the line has finished
WARN_SHOW_S = 4.0  # s the sign stays up for a single pothole


@dataclass
class Hit:
  t: float  # when it hit (s, the detector's clock)
  peak: float  # m/s^2
  up_first: bool | None  # the car was pushed up first (a bump) or dropped first (a hole); None: couldn't tell
  dur: float  # s the shake stayed over the threshold: a bump is a longer, rounder heave than a hole's sharp hit


class JoltDetector:
  """Accelerometer samples in, jolts out. Orientation-free: each axis is high-passed and the result's length is the
  shake, so it works however the comma is mounted. Which way is up comes from a slow average of the readings (gravity),
  so which way the car moved first works however it's mounted too."""
  def __init__(self, tau: float = HIGHPASS_TAU, threshold: float = JOLT_MIN, refractory: float = REFRACTORY_S):
    self.tau, self.threshold, self.refractory = tau, threshold, refractory
    self.low: list[float] | None = None
    self.grav: list[float] | None = None  # ~2 s average: points up (what the sensor feels against gravity)
    self.t_prev: float | None = None
    self.peak = 0.0
    self.peak_t: float | None = None
    self.last_over = 0.0
    self.up_first: bool | None = None
    self.quiet_until = 0.0

  def update(self, t: float, acc: list[float] | tuple[float, ...]) -> Hit | None:
    """t: seconds, acc: (x, y, z) m/s^2. Once a jolt is over (REFRACTORY_S after it), the Hit, else None. Where it hit
    is where the car was at Hit.t, not when this returns (15 m further at highway speed)."""
    if self.low is None or self.t_prev is None or not 0.0 < t - self.t_prev < 0.5:
      self.low, self.grav, self.t_prev = [float(a) for a in acc], [float(a) for a in acc], t  # (re)start: settle first
      self.peak, self.peak_t, self.up_first = 0.0, None, None
      self.quiet_until = t + 1.0
      return None
    dt = t - self.t_prev
    self.t_prev = t
    k = dt / (self.tau + dt)
    self.low = [lo + k * (a - lo) for lo, a in zip(self.low, acc, strict=True)]
    hp = [a - lo for a, lo in zip(acc, self.low, strict=True)]
    shake = math.sqrt(sum(h * h for h in hp))
    out = None
    if self.peak_t is not None and t - self.peak_t >= self.refractory:
      out = Hit(self.peak_t, self.peak, self.up_first, max(dt, self.last_over - self.peak_t + dt))
      self.peak, self.peak_t, self.up_first = 0.0, None, None
      self.quiet_until = t
    if t >= self.quiet_until and shake >= self.threshold:
      if self.peak_t is None:  # a jolt starts: which way did the car go first?
        self.peak_t = t
        g = math.sqrt(sum(x * x for x in self.grav)) or 1.0
        vertical = sum(h * x for h, x in zip(hp, self.grav, strict=True)) / g  # + up, - down
        self.up_first = None if abs(vertical) < VERT_MIN else vertical > 0
      if shake > self.peak:
        self.peak = shake
    if self.peak_t is not None and shake >= self.threshold:
      self.last_over = t
    if self.peak_t is None:  # gravity: only between jolts
      kg = dt / (GRAVITY_TAU + dt)
      self.grav = [gv + kg * (a - gv) for gv, a in zip(self.grav, acc, strict=True)]
    return out


@dataclass
class Jolt:
  lat: float
  lon: float
  bearing: float | None
  speed: float
  peak: float
  drive: str
  time: float = field(default_factory=time.time)  # noqa: TID251  (when it happened, for the map: wall time)
  up_first: bool | None = None
  dur: float | None = None
  slowed: float | None = None  # m/s we slowed down in the few seconds before (braking for a bump)


def write_jolt(j: Jolt, path: Path = JOLTS_PATH) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  try:
    if path.stat().st_size > MAX_FILE_BYTES:
      lines = path.read_text().splitlines()
      path.write_text('\n'.join(lines[len(lines) // 2:]) + '\n')
  except OSError:
    pass
  with open(path, 'a') as f:
    f.write(json.dumps({'t': round(j.time, 1), 'drive': j.drive, 'lat': round(j.lat, 6), 'lon': round(j.lon, 6),
                        'bearing': None if j.bearing is None else round(j.bearing), 'v': round(j.speed, 1),
                        'peak': round(j.peak, 1), 'up': None if j.up_first is None else int(j.up_first),
                        'dur': None if j.dur is None else round(j.dur, 2),
                        'slowed': None if j.slowed is None else round(j.slowed, 1)}) + '\n')


def write_end(drive: str, kind: str, lat: float, lon: float, path: Path = ENDS_PATH) -> None:
  """kind: 'start' or 'end'."""
  path.parent.mkdir(parents=True, exist_ok=True)
  with open(path, 'a') as f:
    f.write(json.dumps({'drive': drive, 'kind': kind, 'lat': round(lat, 5), 'lon': round(lon, 5)}) + '\n')


def save_last_fix(drive: str, lat: float, lon: float, path: Path = LAST_FIX_PATH) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  tmp = path.with_suffix('.tmp')
  tmp.write_text(json.dumps({'drive': drive, 'lat': round(lat, 5), 'lon': round(lon, 5)}))
  os.replace(tmp, path)


def close_last_drive(drive: str, last_path: Path = LAST_FIX_PATH, ends_path: Path = ENDS_PATH) -> None:
  """At the start of a drive: the last position saved by the drive before becomes that drive's end."""
  try:
    last = json.loads(last_path.read_text())
  except (OSError, ValueError):
    return
  if last.get('drive') and last['drive'] != drive:
    write_end(last['drive'], 'end', float(last['lat']), float(last['lon']), ends_path)
  last_path.unlink(missing_ok=True)


def read_ends(path: Path = ENDS_PATH) -> dict[str, dict[str, tuple[float, float]]]:
  """{drive: {'start': (lat, lon), 'end': (lat, lon)}}, as far as known."""
  out: dict[str, dict[str, tuple[float, float]]] = {}
  for d in read_jolts(path):
    try:
      out.setdefault(d['drive'], {})[d['kind']] = (float(d['lat']), float(d['lon']))
    except (KeyError, TypeError, ValueError):
      continue
  return out


def read_jolts(path: Path = JOLTS_PATH) -> list[dict]:
  out = []
  try:
    for line in path.read_text().splitlines():
      try:
        out.append(json.loads(line))
      except ValueError:
        continue  # a line cut off by a power loss
  except OSError:
    pass
  return out


class Track:
  """The last few seconds of GPS fixes, to look up where the car was at a given moment."""
  def __init__(self, keep_s: float = 3.0):
    self.keep_s = keep_s
    self.fixes: list[tuple[float, float, float, float | None, float]] = []  # (t, lat, lon, bearing, speed)

  def add(self, t: float, lat: float, lon: float, bearing: float | None, speed: float) -> None:
    self.fixes.append((t, lat, lon, bearing, speed))
    while self.fixes and self.fixes[0][0] < t - self.keep_s:
      self.fixes.pop(0)

  def at(self, t: float) -> tuple[float, float, float | None, float] | None:
    """(lat, lon, bearing, speed) at time t: the nearest fix, moved along the heading by the time between (GPS comes 10
    times a second, ~2 m apart at highway speed). None without a fix within a second."""
    if not self.fixes:
      return None
    ft, lat, lon, bearing, speed = min(self.fixes, key=lambda f: abs(f[0] - t))
    if abs(ft - t) > 1.0:
      return None
    if bearing is not None:
      d = speed * (t - ft)
      lat += math.degrees(d * math.cos(math.radians(bearing)) / EARTH_R)
      lon += math.degrees(d * math.sin(math.radians(bearing)) / (EARTH_R * math.cos(math.radians(lat))))
    return lat, lon, bearing, speed


def distance_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
  x = math.radians(lon2 - lon1) * math.cos(math.radians((lat1 + lat2) / 2))
  return EARTH_R * math.hypot(x, math.radians(lat2 - lat1))


def heading_diff(a: float | None, b: float | None) -> float:
  if a is None or b is None:
    return 0.0  # unknown heading: don't split on it
  return abs((a - b + 180.0) % 360.0 - 180.0)


@dataclass
class Spot:
  lat: float
  lon: float
  bearing: float | None
  hits: int = 0
  drives: set = field(default_factory=set)
  worst: float = 0.0
  last: float = 0.0
  speeds: list = field(default_factory=list)  # m/s at each hit
  slowed: list = field(default_factory=list)  # m/s slowed down before each hit (where known)
  ups: list = field(default_factory=list)  # 1 pushed up first, 0 dropped first (where known)
  fixed_kind: str | None = None  # from another comma's file
  source: str = 'felt'  # 'felt' (our jolts), 'report' (yours) or 'shared' (another comma's)

  @property
  def kind(self) -> str:
    return self.fixed_kind or classify(self.speeds, self.slowed, self.ups)


def _median(xs: list) -> float | None:
  xs = sorted(x for x in xs if x is not None)
  return xs[len(xs) // 2] if xs else None


def classify(speeds: list, slowed: list, ups: list) -> str:
  """'bump' or 'pothole'. A speed bump is taken slowly (under BUMP_MAX_SPEED), usually after slowing down for it, and
  pushes the car up first; a pothole is a hit at any speed that drops the car first. Slow and (slowed down for it, or
  up first on most hits) is a bump; anything else is a pothole. With no slowdown/direction known (jolts from before
  these were noted), only very slow ones count as bumps."""
  v = _median(speeds)
  if v is None or v > BUMP_MAX_SPEED:
    return 'pothole'
  slow = _median(slowed)
  known_ups = [u for u in ups if u is not None]
  up_most = bool(known_ups) and sum(known_ups) * 2 > len(known_ups)
  if slow is None and not known_ups:
    return 'bump' if v <= BUMP_ONLY_SPEED else 'pothole'
  return 'bump' if (slow is not None and slow >= BUMP_SLOWED) or up_most else 'pothole'


def ends_places(ends: dict[str, dict[str, tuple[float, float]]]) -> list[tuple[float, float]]:
  """Every place a drive started or ended (read_ends())."""
  return [p for e in ends.values() for p in e.values()]


def near_place(lat: float, lon: float, places: list[tuple[float, float]], radius: float = HOME_QUIET_M) -> bool:
  return any(distance_m(lat, lon, p[0], p[1]) < radius for p in places)


def away_from(found: list[Spot], places: list[tuple[float, float]], radius: float = HOME_QUIET_M) -> list[Spot]:
  """The spots not within radius of any of the places (your own reports always kept)."""
  return [s for s in found if s.source == 'report' or not near_place(s.lat, s.lon, places, radius)]


def spots(jolts: list[dict], radius: float = SPOT_RADIUS, heading: float = SPOT_HEADING) -> list[Spot]:
  """Jolts grouped into spots (each one's position the average of its jolts), worst first: most drives, then the
  hardest hit."""
  out: list[Spot] = []
  grid: dict[tuple[int, int], list[Spot]] = {}  # ~radius-sized cells: only the 9 around a jolt are looked at
  cell = radius / 111_000.0

  def key(lat, lon):
    return int(math.floor(lat / cell)), int(math.floor(lon / cell))

  for j in sorted(jolts, key=lambda j: j.get('t', 0)):
    if float(j.get('peak', JOLT_MIN)) < JOLT_MIN:
      continue  # felt under an older, lower threshold: too small to count now
    best = None
    ci, cj = key(j['lat'], j['lon'])
    near = [s for di in (-1, 0, 1) for dj in (-1, 0, 1) for s in grid.get((ci + di, cj + dj), [])]
    for s in near:
      d = distance_m(s.lat, s.lon, j['lat'], j['lon'])
      if d <= radius and heading_diff(s.bearing, j.get('bearing')) <= heading and (best is None or d < best[0]):
        best = (d, s)
    if best is None:
      out.append(Spot(j['lat'], j['lon'], j.get('bearing')))
      s = out[-1]
      grid.setdefault(key(s.lat, s.lon), []).append(s)  # filed where it started (it moves less than a cell)
    else:
      s = best[1]
      s.lat += (j['lat'] - s.lat) / (s.hits + 1)
      s.lon += (j['lon'] - s.lon) / (s.hits + 1)
      if s.bearing is None:
        s.bearing = j.get('bearing')
    s.hits += 1
    s.speeds.append(j.get('v'))
    s.slowed.append(j.get('slowed'))
    s.ups.append(j.get('up'))
    s.drives.add(j.get('drive'))
    s.worst = max(s.worst, j.get('peak', 0.0))
    s.last = max(s.last, j.get('t', 0.0))
  return sorted(out, key=lambda s: (-len(s.drives), -s.worst))


def offset_m(lat: float, lon: float, lat2: float, lon2: float) -> tuple[float, float]:
  """(north, east) metres from (lat, lon) to (lat2, lon2)."""
  return (math.radians(lat2 - lat) * EARTH_R,
          math.radians(lon2 - lon) * EARTH_R * math.cos(math.radians((lat + lat2) / 2)))


@dataclass
class PotholeWarning:
  spot: int  # the first spot of the stretch (index into Warner.spots)
  dist: float  # m ahead
  kind: str  # 'pothole' (one or two close together), 'rough' (a rough stretch: ROUGH_MIN or more), 'bump' (speed bumps)
  count: int  # spots in the stretch
  show_s: float  # how long the sign stays up: until we're past the last one


class Warner:
  """Which known spots are coming up: on our line of travel, going our way, WARN_AHEAD_S ahead. Spots close together
  are warned about together, once, as one stretch. A spot warns again on the next approach."""
  def __init__(self, found: list[Spot], min_drives: int = WARN_MIN_DRIVES):
    self.spots = [s for s in found if len(s.drives) >= min_drives]
    self.warned: set[int] = set()
    self.last_at, self.last_kind = -1e9, None

  def update(self, lat: float, lon: float, bearing: float | None, speed: float, now: float = 0.0) -> list[PotholeWarning]:
    """The warning to give now, if any (at most one)."""
    if bearing is None or speed < MIN_SPEED:
      return []
    ahead_m = max(WARN_MIN_M, speed * (WARN_AHEAD_STREET_S if speed < STREET_SPEED else WARN_AHEAD_S))
    hx, hy = math.cos(math.radians(bearing)), math.sin(math.radians(bearing))
    on_road = []  # (metres ahead, index) of spots on our line of travel, going our way
    for i, s in enumerate(self.spots):
      n, e = offset_m(lat, lon, s.lat, s.lon)
      along, across = n * hx + e * hy, abs(-n * hy + e * hx)
      if along < -5.0 or math.hypot(n, e) > WARN_REARM_M:
        self.warned.discard(i)  # behind us or far away: the next approach warns again
        continue
      if across <= WARN_LATERAL_M and heading_diff(s.bearing, bearing) <= WARN_HEADING:
        on_road.append((along, i))
    due = [(along, i) for along, i in on_road if i not in self.warned and along <= ahead_m]
    if not due:
      return []
    first_along, first = min(due)
    kind = self.spots[first].kind
    # at most one warning every WARN_COOLDOWN_S; a different kind (a pothole right after a speed bump) sooner
    if now < self.last_at + (WARN_COOLDOWN_S if kind == self.last_kind else WARN_OTHER_KIND_S):
      return []
    # the stretch: from the first one on, each next spot of the same kind on our road within GROUP_GAP_M of the one
    # before (speed bumps and potholes are warned about separately)
    group, last = [first], first_along
    for along, i in sorted(on_road):
      if along <= first_along or i == first or self.spots[i].kind != kind:
        continue
      if along - last > GROUP_GAP_M:
        break
      group.append(i)
      last = along
    self.warned.update(group)
    self.last_at, self.last_kind = now, kind
    show = max(WARN_SHOW_S, min(60.0, (last + 10.0) / max(speed, 1.0)))
    if kind == 'bump':
      what = 'bump'
    else:
      what = 'rough' if len(group) >= ROUGH_MIN else 'pothole'
    return [PotholeWarning(first, first_along, what, len(group), show)]


def write_warning(w: PotholeWarning, now: float, path: str = WARN_PATH) -> None:
  tmp = f"{path}.{os.getpid()}.tmp"
  try:
    with open(tmp, 'w') as f:
      json.dump({'time': now, 'id': f"{w.spot}-{now:.1f}", 'dist': round(w.dist), 'kind': w.kind, 'count': w.count,
                 'show': round(w.show_s, 1)}, f)
    os.replace(tmp, path)
  except OSError:
    pass


def read_warning(now: float, path: str = WARN_PATH) -> dict | None:
  """The warning written in the last WARN_FRESH_S (time.monotonic): {'id', 'dist', 'kind', 'count', 'show'}, else None."""
  try:
    with open(path) as f:
      w = json.load(f)
    if 0.0 <= now - float(w['time']) <= WARN_FRESH_S:
      return {'id': str(w['id']), 'dist': float(w['dist']), 'kind': str(w.get('kind', 'pothole')),
              'count': int(w.get('count', 1)), 'show': float(w.get('show', WARN_SHOW_S))}
  except (OSError, ValueError, KeyError, TypeError):
    pass
  return None


def to_kml(found: list[Spot]) -> str:
  marks = []
  for i, s in enumerate(found, 1):
    when = time.strftime('%Y-%m-%d', time.localtime(s.last)) if s.last else '?'
    desc = (f"felt on {len(s.drives)} drive(s), {s.hits} jolt(s), hardest {s.worst:.1f} m/s2, last {when}" +
            (f", heading {s.bearing:.0f}" if s.bearing is not None else ""))
    name = "Speed bump" if s.kind == 'bump' else "Pothole"
    marks.append(f"<Placemark><name>{name} {i}</name><description>{desc}</description>" +
                 f"<Point><coordinates>{s.lon:.6f},{s.lat:.6f},0</coordinates></Point></Placemark>")
  return ('<?xml version="1.0" encoding="UTF-8"?>\n<kml xmlns="http://www.opengis.net/kml/2.2"><Document>' +
          '<name>Rough spots</name>' + ''.join(marks) + '</Document></kml>\n')


def forget_near(lat: float, lon: float, radius: float, bearing: float | None = None, path: Path = JOLTS_PATH,
                reports_path: Path = REPORTED_PATH) -> tuple[int, int]:
  """Fixed: forget every felt jolt (and your reports) within radius m of here (going `bearing` only, if given). They
  stop warning from the next drive and aren't shared any more. Returns (jolts, reports) forgotten."""
  def near(d):
    return distance_m(lat, lon, float(d['lat']), float(d['lon'])) <= radius and \
      (bearing is None or heading_diff(d.get('bearing'), bearing) <= SPOT_HEADING)
  gone = 0
  kept = []
  for d in read_jolts(path):
    if near(d):
      gone += 1
    else:
      kept.append(d)
  if gone:
    path.write_text(''.join(json.dumps(d) + '\n' for d in kept))
  reports = read_reports(reports_path)
  kept_r = [d for d in reports if not near(d)]
  if len(kept_r) != len(reports):
    reports_path.write_text(''.join(json.dumps(d) + '\n' for d in kept_r))
  return gone, len(reports) - len(kept_r)


def spot_key(s: Spot) -> str:
  return f"{s.lat:.5f},{s.lon:.5f},{'-' if s.bearing is None else round(s.bearing)}"


class PassWatcher:
  """Notices when we drive right over a known pothole: within PASS_LATERAL_M across, going its way, and how we came up
  to it: in the last few seconds before it, did the driver steer (openpilot never steers around potholes) or the car
  swing off the lane's center (a dodge), or was the blinker on (a lane change, so it can't tell)? update() returns each
  spot just passed (once we're 30 m beyond it) with that verdict; the caller adds whether there was a jolt (passed())."""
  def __init__(self, found: list[Spot]):
    self.spots = [s for s in found if s.kind != 'bump']  # speed bumps aren't cleared: crossed slowly they may not jolt
    self.near: dict[int, float] = {}  # spot index -> when we were right at it
    self.approach: dict[int, dict] = {}  # spot index -> what happened coming up to it

  def update(self, lat: float, lon: float, bearing: float | None, speed: float, now: float, steered: bool = False,
             blinker: bool = False, lane_offset: float | None = None) -> list[tuple[int, float, str]]:
    """(spot index, when we were at it, 'clean' / 'dodged' / 'unclear') for each pothole we've just driven past.
    steered: the driver is turning the wheel; lane_offset: m from the lane's center (None: no lane lines seen)."""
    if bearing is None or speed < RECORD_MIN_SPEED:
      return []
    hx, hy = math.cos(math.radians(bearing)), math.sin(math.radians(bearing))
    approach_m = max(40.0, speed * APPROACH_S)
    out = []
    for i, s in enumerate(self.spots):
      n, e = offset_m(lat, lon, s.lat, s.lon)
      if abs(n) > 200 or abs(e) > 200:
        self.near.pop(i, None)
        self.approach.pop(i, None)
        continue
      along, across = n * hx + e * hy, abs(-n * hy + e * hx)
      if heading_diff(s.bearing, bearing) > WARN_HEADING:
        continue
      if 0.0 < along <= approach_m and across <= 15.0 and i not in self.near:
        a = self.approach.setdefault(i, {'steered': False, 'blinker': False, 'off': False, 'lanes': False})
        a['steered'] |= steered
        a['blinker'] |= blinker
        if lane_offset is not None:
          a['lanes'] = True
          a['off'] |= abs(lane_offset) > OFF_CENTER_M
      if i not in self.near and -3.0 <= along <= 3.0 and across <= PASS_LATERAL_M:
        self.near[i] = now  # right over it
      elif i in self.near and along < -30.0:  # far enough on that a jolt there has been reported
        a = self.approach.pop(i, None) or {'steered': False, 'blinker': False, 'off': False, 'lanes': False}
        if a['blinker']:
          verdict = 'unclear'  # a lane change
        elif a['steered'] or a['off']:
          verdict = 'dodged'
        elif not a['lanes']:
          verdict = 'unclear'  # no lane lines: can't tell if we were centered
        else:
          verdict = 'clean'
        out.append((i, self.near.pop(i), verdict))
    return out


def passed(s: Spot, outcome: str, passes_path: Path = PASSES_PATH, jolts_path: Path = JOLTS_PATH,
           reports_path: Path = REPORTED_PATH, cleared_path: Path = CLEARED_PATH) -> bool:
  """Count a pass over spot s. outcome: 'smooth' (centered, no steering, no jolt) adds one; 'hit' (a jolt there) or
  'dodged' (the driver steered around it: most likely it's still there) starts the count over; 'unclear' (a lane
  change, no lane lines) changes nothing. At SMOOTH_PASSES in a row it's cleared: our jolts there forgotten, your
  report there removed, another comma's spot ignored. True when cleared."""
  try:
    counts = json.loads(passes_path.read_text())
  except (OSError, ValueError):
    counts = {}
  key = spot_key(s)
  if outcome == 'unclear':
    return False
  counts[key] = counts.get(key, 0) + 1 if outcome == 'smooth' else 0
  cleared = counts[key] >= SMOOTH_PASSES
  if cleared:
    del counts[key]
    if s.source == 'shared':
      cleared_path.parent.mkdir(parents=True, exist_ok=True)
      with open(cleared_path, 'a') as f:
        f.write(json.dumps({'t': round(time.time()), 'lat': round(s.lat, 5), 'lon': round(s.lon, 5),  # noqa: TID251
                            'bearing': s.bearing}) + '\n')
    else:
      forget_near(s.lat, s.lon, SPOT_RADIUS * 1.5, s.bearing, path=jolts_path, reports_path=reports_path)
  passes_path.parent.mkdir(parents=True, exist_ok=True)
  passes_path.write_text(json.dumps(counts))
  return cleared


def is_cleared(lat: float, lon: float, bearing: float | None, cleared_path: Path = CLEARED_PATH,
               now: float | None = None) -> bool:
  """An other comma's spot we've driven over smoothly SMOOTH_PASSES times (within CLEARED_DAYS)."""
  now = time.time() if now is None else now  # noqa: TID251
  for d in read_jolts(cleared_path):
    try:
      if now - float(d['t']) <= CLEARED_DAYS * 86400 and distance_m(lat, lon, d['lat'], d['lon']) <= SPOT_RADIUS and \
         heading_diff(d.get('bearing'), bearing) <= SPOT_HEADING:
        return True
    except (KeyError, TypeError, ValueError):
      continue
  return False


def read_reports(path: Path = REPORTED_PATH) -> list[dict]:
  return [d for d in read_jolts(path) if 'lat' in d and 'lon' in d]


def add_report(lat: float, lon: float, kind: str = 'pothole', bearing: float | None = None, note: str = '',
               path: Path = REPORTED_PATH) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  with open(path, 'a') as f:
    f.write(json.dumps({'t': round(time.time()), 'lat': round(lat, 6), 'lon': round(lon, 6),  # noqa: TID251
                        'kind': 'bump' if kind == 'bump' else 'pothole',
                        'bearing': None if bearing is None else round(bearing) % 360, 'note': note}) + '\n')


def remove_report(n: int, path: Path = REPORTED_PATH) -> dict | None:
  """Remove the n-th report (1-based, as `reports` lists them); returns it, or None if there's no such one."""
  reports = read_reports(path)
  if not 1 <= n <= len(reports):
    return None
  gone = reports.pop(n - 1)
  path.write_text(''.join(json.dumps(d) + '\n' for d in reports))
  return gone


def reported_spots(path: Path = REPORTED_PATH) -> list[Spot]:
  """Your reports as spots that warn right away. Without a heading, they warn going either way."""
  out = []
  for d in read_reports(path):
    s = Spot(float(d['lat']), float(d['lon']), d.get('bearing'))
    s.drives = {f'reported:{i}' for i in range(WARN_MIN_DRIVES)}  # counts as confirmed (WARN_MIN_DRIVES)
    s.fixed_kind = d.get('kind', 'pothole')
    s.source = 'report'
    out.append(s)
  return out


def main(argv: list[str] | None = None) -> None:
  ap = argparse.ArgumentParser(description="Rough spots (potholes, bumps) the comma felt on your drives.")
  sub = ap.add_subparsers(dest='cmd', required=True)
  ls = sub.add_parser('list', help='spots felt on several drives, worst first')
  ls.add_argument('--min-drives', type=int, default=WARN_MIN_DRIVES)
  ex = sub.add_parser('export', help='write the spots as KML (Google My Maps, Google Earth)')
  ex.add_argument('out', type=Path)
  ex.add_argument('--min-drives', type=int, default=WARN_MIN_DRIVES)
  sub.add_parser('clear', help='delete every recorded jolt')
  rp = sub.add_parser('report', help='report a pothole or speed bump yourself: warned about from the next drive')
  rp.add_argument('lat', type=float)
  rp.add_argument('lon', type=float)
  rp.add_argument('--bump', action='store_true', help='a speed bump (default: a pothole)')
  rp.add_argument('--heading', type=float, help='only going this way (degrees, 0 north, 90 east); default: either way')
  rp.add_argument('--note', default='')
  sub.add_parser('reports', help='list your reports')
  ur = sub.add_parser('unreport', help='remove one of your reports (its number in `reports`)')
  ur.add_argument('n', type=int)
  fx = sub.add_parser('fixed', help='a spot was fixed: forget it (its number in `list`, with the same --min-drives)')
  fx.add_argument('n', type=int)
  fx.add_argument('--min-drives', type=int, default=WARN_MIN_DRIVES)
  fn = sub.add_parser('fixed-near', help='forget every spot around a place (all fixed, a repaved street)')
  fn.add_argument('lat', type=float)
  fn.add_argument('lon', type=float)
  fn.add_argument('--radius', type=float, default=50.0, help='metres around it (default 50)')
  args = ap.parse_args(argv)
  if args.cmd == 'report':
    add_report(args.lat, args.lon, 'bump' if args.bump else 'pothole', args.heading, args.note)
    print(f"reported a {'speed bump' if args.bump else 'pothole'} at {args.lat:.6f}, {args.lon:.6f}" +
          (f", heading {args.heading:.0f}" if args.heading is not None else ", either way") +
          ": warned about from the next drive")
    return
  if args.cmd == 'reports':
    reports = read_reports()
    print(f"{len(reports)} report(s)")
    for i, d in enumerate(reports, 1):
      head = f"heading {d['bearing']:3d}" if d.get('bearing') is not None else "either way "
      print(f"{i:3d}. {'speed bump' if d.get('kind') == 'bump' else 'pothole   '}  {d['lat']:.6f}, {d['lon']:.6f}  {head}  " +
            d.get('note', ''))
    return
  if args.cmd == 'fixed':
    found = [s for s in spots(read_jolts(JOLTS_PATH)) if len(s.drives) >= args.min_drives]
    if not 1 <= args.n <= len(found):
      print(f"no spot {args.n} (see `list --min-drives {args.min_drives}`)")
      return
    s = found[args.n - 1]
    j, _ = forget_near(s.lat, s.lon, SPOT_RADIUS * 1.5, s.bearing, path=JOLTS_PATH,
                       reports_path=Path('/nonexistent'))  # its jolts, not your reports
    print(f"forgot spot {args.n} at {s.lat:.6f}, {s.lon:.6f} ({j} jolt(s)): no more warnings there")
    return
  if args.cmd == 'fixed-near':
    j, rep = forget_near(args.lat, args.lon, args.radius, path=JOLTS_PATH, reports_path=REPORTED_PATH)
    print(f"forgot {j} jolt(s) and {rep} report(s) within {args.radius:.0f} m of {args.lat:.6f}, {args.lon:.6f}")
    return
  if args.cmd == 'unreport':
    gone = remove_report(args.n)
    print(f"removed {gone['lat']:.6f}, {gone['lon']:.6f}" if gone else f"no report {args.n} (see `reports`)")
    return
  if args.cmd == 'clear':
    JOLTS_PATH.unlink(missing_ok=True)
    print("cleared")
    return
  jolts = read_jolts()
  found = [s for s in spots(jolts) if len(s.drives) >= args.min_drives]
  if args.cmd == 'export':
    args.out.write_text(to_kml(found))
    print(f"{len(found)} spot(s) -> {args.out}")
    return
  print(f"{len(jolts)} jolt(s) on {len({j.get('drive') for j in jolts})} drive(s); " +
        f"{len(found)} spot(s) felt on {args.min_drives}+ drives")
  for i, s in enumerate(found, 1):
    head = f"heading {s.bearing:3.0f}" if s.bearing is not None else "heading  ? "
    kind = "speed bump" if s.kind == 'bump' else "pothole   "
    print(f"{i:3d}. {kind}  {s.lat:.6f}, {s.lon:.6f}  {head}  drives {len(s.drives):2d}  jolts {s.hits:3d}  " +
          f"hardest {s.worst:4.1f} m/s2")


if __name__ == '__main__':
  main()
