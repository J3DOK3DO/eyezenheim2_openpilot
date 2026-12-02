"""Potholes from your own drives: sharp jolts the comma feels, with where they happened.

A pothole (or a bad patch, a raised manhole, a speed bump) hits the car as a short, sharp shake. The comma's
accelerometer (104 samples a second) feels it: JoltDetector takes out gravity and the slow parts of driving
(braking, speeding up, turning, hills) with a high-pass filter, and what's left spikes for a fraction of a second on a
hit. A spike of at least JOLT_MIN while moving is one jolt, written with the GPS position, heading and speed to
JOLTS_PATH (one JSON line each, kept on the comma).

One jolt can be anything (a dropped phone, a bump); a spot that jolts on several drives going the same way is a real
rough spot. `spots()` groups jolts within SPOT_RADIUS m and SPOT_HEADING degrees of each other and counts the drives.

  python -m openpilot.selfdrive.potholes.jolts list              # spots felt on 2+ drives, worst first
  python -m openpilot.selfdrive.potholes.jolts list --min-drives 1
  python -m openpilot.selfdrive.potholes.jolts export spots.kml  # for Google My Maps / Google Earth
  python -m openpilot.selfdrive.potholes.jolts clear             # start over

Speed bumps show up too: they jolt every time. It never affects driving; it only writes the file.

Warnings: spots felt on WARN_MIN_DRIVES+ drives are watched while driving. One WARN_AHEAD_S ahead on our road, going
our way, gets "Pothole ahead." from the narrator voice (potholed writes WARN_PATH, the narrator says it once). Spots
close together (GROUP_GAP_M) are one stretch: ROUGH_MIN or more gets "Rough road ahead." once, with the sign up until
we're past the last one; at most one warning every WARN_COOLDOWN_S.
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
MAX_FILE_BYTES = 20_000_000  # ~100k jolts: past this the oldest half goes
HIGHPASS_TAU = 0.25  # s: slower than this (braking, turns, hills, gravity) isn't a jolt
JOLT_MIN = 3.0  # m/s^2 of shake to count (normal road texture stays under ~1.5)
MIN_SPEED = 4.0  # m/s (~9 mph): slower (parking, a door, getting in) isn't counted
REFRACTORY_S = 0.6  # s: one hit's ringing (and the rear wheels over the same hole) is one jolt
SPOT_RADIUS = 12.0  # m: jolts this close are the same spot
SPOT_HEADING = 45.0  # degrees: and going the same way (the other side of the road is another lane)
EARTH_R = 6_371_000.0
WARN_PATH = '/dev/shm/pothole_ahead.json'
WARN_MIN_DRIVES = 2  # a spot is warned about once it's been felt on this many drives
WARN_AHEAD_S = 5.0  # s before reaching it (~70 m at 30 mph, ~150 m at 65 mph)
WARN_MIN_M = 30.0  # m: never later than this
WARN_LATERAL_M = 10.0  # m off our line of travel: further is another road or the far lanes
WARN_HEADING = 30.0  # degrees between our heading and the spot's
WARN_REARM_M = 300.0  # m: past this (or behind us) a spot can warn again on the next approach
WARN_FRESH_S = 2.0  # s a warning note stays good for
GROUP_GAP_M = 80.0  # m: known spots on our road closer together than this are one stretch
ROUGH_MIN = 3  # spots in one stretch to call it a rough stretch ("Rough road ahead." once, not one per pothole)
WARN_COOLDOWN_S = 10.0  # s: at most one warning this often
WARN_SHOW_S = 4.0  # s the sign stays up for a single pothole


class JoltDetector:
  """Accelerometer samples in, jolt peaks (m/s^2) out. Orientation-free: each axis is high-passed and the result's
  length is the shake, so it works however the comma is mounted."""
  def __init__(self, tau: float = HIGHPASS_TAU, threshold: float = JOLT_MIN, refractory: float = REFRACTORY_S):
    self.tau, self.threshold, self.refractory = tau, threshold, refractory
    self.low: list[float] | None = None
    self.t_prev: float | None = None
    self.peak = 0.0
    self.peak_t: float | None = None
    self.quiet_until = 0.0

  def update(self, t: float, acc: list[float] | tuple[float, ...]) -> tuple[float, float] | None:
    """t: seconds, acc: (x, y, z) m/s^2. Once a jolt is over (REFRACTORY_S after it): (when it hit, its peak), else
    None. Where it hit is where the car was then, not when this returns (15 m further at highway speed)."""
    if self.low is None or self.t_prev is None or not 0.0 < t - self.t_prev < 0.5:
      self.low, self.t_prev, self.peak, self.peak_t = [float(a) for a in acc], t, 0.0, None  # (re)start: settle first
      self.quiet_until = t + 1.0
      return None
    dt = t - self.t_prev
    self.t_prev = t
    k = dt / (self.tau + dt)
    self.low = [lo + k * (a - lo) for lo, a in zip(self.low, acc, strict=True)]
    shake = math.sqrt(sum((a - lo) ** 2 for a, lo in zip(acc, self.low, strict=True)))
    out = None
    if self.peak_t is not None and t - self.peak_t >= self.refractory:
      out, self.peak, self.peak_t = (self.peak_t, self.peak), 0.0, None
      self.quiet_until = t
    if t >= self.quiet_until and shake >= self.threshold and shake > self.peak:
      self.peak = shake
      if self.peak_t is None:
        self.peak_t = t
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
                        'peak': round(j.peak, 1)}) + '\n')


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


def spots(jolts: list[dict], radius: float = SPOT_RADIUS, heading: float = SPOT_HEADING) -> list[Spot]:
  """Jolts grouped into spots (each one's position the average of its jolts), worst first: most drives, then the
  hardest hit."""
  out: list[Spot] = []
  grid: dict[tuple[int, int], list[Spot]] = {}  # ~radius-sized cells: only the 9 around a jolt are looked at
  cell = radius / 111_000.0

  def key(lat, lon):
    return int(math.floor(lat / cell)), int(math.floor(lon / cell))

  for j in sorted(jolts, key=lambda j: j.get('t', 0)):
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
  kind: str  # 'pothole' (one or two close together) or 'rough' (a rough stretch: ROUGH_MIN or more)
  count: int  # spots in the stretch
  show_s: float  # how long the sign stays up: until we're past the last one


class Warner:
  """Which known spots are coming up: on our line of travel, going our way, WARN_AHEAD_S ahead. Spots close together
  are warned about together, once, as one stretch. A spot warns again on the next approach."""
  def __init__(self, found: list[Spot], min_drives: int = WARN_MIN_DRIVES):
    self.spots = [s for s in found if len(s.drives) >= min_drives]
    self.warned: set[int] = set()
    self.next_ok = 0.0

  def update(self, lat: float, lon: float, bearing: float | None, speed: float, now: float = 0.0) -> list[PotholeWarning]:
    """The warning to give now, if any (at most one)."""
    if bearing is None or speed < MIN_SPEED:
      return []
    ahead_m = max(WARN_MIN_M, speed * WARN_AHEAD_S)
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
    if not due or now < self.next_ok:
      return []
    first_along, first = min(due)
    # the stretch: from the first one on, each next spot on our road within GROUP_GAP_M of the one before
    group, last = [first], first_along
    for along, i in sorted(on_road):
      if along <= first_along or i == first:
        continue
      if along - last > GROUP_GAP_M:
        break
      group.append(i)
      last = along
    self.warned.update(group)
    self.next_ok = now + WARN_COOLDOWN_S
    show = max(WARN_SHOW_S, min(60.0, (last + 10.0) / max(speed, 1.0)))
    return [PotholeWarning(first, first_along, 'rough' if len(group) >= ROUGH_MIN else 'pothole', len(group), show)]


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
    marks.append(f"<Placemark><name>Rough spot {i}</name><description>{desc}</description>" +
                 f"<Point><coordinates>{s.lon:.6f},{s.lat:.6f},0</coordinates></Point></Placemark>")
  return ('<?xml version="1.0" encoding="UTF-8"?>\n<kml xmlns="http://www.opengis.net/kml/2.2"><Document>' +
          '<name>Rough spots</name>' + ''.join(marks) + '</Document></kml>\n')


def main(argv: list[str] | None = None) -> None:
  ap = argparse.ArgumentParser(description="Rough spots (potholes, bumps) the comma felt on your drives.")
  sub = ap.add_subparsers(dest='cmd', required=True)
  ls = sub.add_parser('list', help='spots felt on several drives, worst first')
  ls.add_argument('--min-drives', type=int, default=2)
  ex = sub.add_parser('export', help='write the spots as KML (Google My Maps, Google Earth)')
  ex.add_argument('out', type=Path)
  ex.add_argument('--min-drives', type=int, default=2)
  sub.add_parser('clear', help='delete every recorded jolt')
  args = ap.parse_args(argv)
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
    print(f"{i:3d}. {s.lat:.6f}, {s.lon:.6f}  {head}  drives {len(s.drives):2d}  jolts {s.hits:3d}  " +
          f"hardest {s.worst:4.1f} m/s2")


if __name__ == '__main__':
  main()
