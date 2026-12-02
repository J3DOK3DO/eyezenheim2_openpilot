"""Learn stop signs from driving: where the car came to a full stop just after its camera saw a stop sign.

A stop counts as a sighting when all of these hold:
- the car's Traffic Sign Recognition reported a stop sign (code 121) within the last SIGN_WITHIN_M metres
- a full stop (below STOP_V for STOP_HOLD_S) after driving at least MOVING_V: not creeping in a queue
- no car stopped close in front (a queue behind someone, not the stop line)
- a good GPS fix, and no traffic signal on the map within SIGNAL_NEAR_M (a red light, not a stop sign)
- not already known: one of your own stops, or an OpenStreetMap stop, within KNOWN_NEAR_M going this way

Sightings within MERGE_M and MERGE_DEG of each other are the same stop. Seen on CONFIRM_DRIVES different drives, it
becomes one of your own stops (map_stops.MY_STOPS_PATH, note "learned ...") and the car slows for it like any other.
Until then it's a candidate in LEARNED_PATH, which does nothing. Runs in map_stopsd (MapStopSigns on, LearnStopSigns on).
"""
import json
import math
import time
from pathlib import Path

from openpilot.selfdrive.controls.lib import map_stops as ms

LEARNED_PATH = ms.CACHE_DIR / 'learned_stops.json'  # candidates: [{"lat", "lon", "bearing", "drives", "first", "last"}]
TSR_VERSION, TSR_STOP = 2, 121
SIGN_WITHIN_M = 150.0  # the sign was seen at most this far back along the road
SIGN_WITHIN_S = 30.0  # ... and this long ago
STOP_V = 0.3  # m/s: stopped
STOP_HOLD_S = 0.5
MOVING_V = 4.0  # m/s: drove at least this fast since the last stop (a real approach, not a crawl)
LEAD_NEAR_M = 12.0  # a car closer than this in front: we're queued behind it
MAX_ACCURACY = 10.0  # m
SIGNAL_NEAR_M = 50.0
KNOWN_NEAR_M = 25.0
KNOWN_DEG = 45.0
MERGE_M = 15.0
MERGE_DEG = 30.0
CONFIRM_DRIVES = 2


def dist_m(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
  k = 111_320.0
  return math.hypot((lat2 - lat1) * k, (lon2 - lon1) * k * math.cos(math.radians((lat1 + lat2) / 2)))


def angle_diff(a: float, b: float) -> float:
  return abs((a - b + 180.0) % 360.0 - 180.0)


def load_candidates(path: Path = LEARNED_PATH) -> list[dict]:
  try:
    data = json.loads(Path(path).read_text())
    return [c for c in data if all(k in c for k in ('lat', 'lon', 'bearing', 'drives'))]
  except (OSError, ValueError, TypeError):
    return []


def save_candidates(cands: list[dict], path: Path = LEARNED_PATH) -> None:
  Path(path).parent.mkdir(parents=True, exist_ok=True)
  tmp = Path(f"{path}.tmp")
  tmp.write_text(json.dumps(cands, indent=1))
  tmp.replace(path)


def record_sighting(lat: float, lon: float, bearing: float, drive: str, cands_path: Path = LEARNED_PATH,
                    mine_path: Path = ms.MY_STOPS_PATH, now: float | None = None) -> str:
  """Add a sighting. Returns 'new', 'seen' (same drive again: no change), 'counted', or 'learned' (now your own stop)."""
  now = time.time() if now is None else now
  cands = load_candidates(cands_path)
  match = None
  for c in cands:
    if dist_m(lat, lon, c['lat'], c['lon']) <= MERGE_M and angle_diff(bearing, c['bearing']) <= MERGE_DEG:
      match = c
      break
  if match is None:
    cands.append({'lat': round(lat, 7), 'lon': round(lon, 7), 'bearing': round(bearing % 360, 1), 'drives': [drive],
                  'first': round(now), 'last': round(now)})
    save_candidates(cands, cands_path)
    return 'new'
  if drive in match['drives']:
    return 'seen'
  # average the position and heading over the drives that saw it
  n = len(match['drives'])
  match['lat'] = round((match['lat'] * n + lat) / (n + 1), 7)
  match['lon'] = round((match['lon'] * n + lon) / (n + 1), 7)
  d = (bearing - match['bearing'] + 180.0) % 360.0 - 180.0
  match['bearing'] = round((match['bearing'] + d / (n + 1)) % 360.0, 1)
  match['drives'].append(drive)
  match['last'] = round(now)
  if len(match['drives']) >= CONFIRM_DRIVES:
    cands.remove(match)
    save_candidates(cands, cands_path)
    ms.add_my_stop(match['lat'], match['lon'], match['bearing'],
                   f"learned {time.strftime('%Y-%m-%d', time.localtime(now))}", path=mine_path)
    return 'learned'
  save_candidates(cands, cands_path)
  return 'counted'


def known_near(lat: float, lon: float, bearing: float, my_stops: list[dict], osm_stops: list[tuple[float, float]]) -> bool:
  for st in my_stops:
    if dist_m(lat, lon, st['lat'], st['lon']) <= KNOWN_NEAR_M and angle_diff(bearing, st['bearing']) <= KNOWN_DEG:
      return True
  return any(dist_m(lat, lon, la, lo) <= KNOWN_NEAR_M for la, lo in osm_stops)


def signal_near(lat: float, lon: float, signals: list[tuple[float, float]]) -> bool:
  return any(dist_m(lat, lon, la, lo) <= SIGNAL_NEAR_M for la, lo in signals)


class StopLearner:
  """Fed the car's state ~10x a second; reports a sighting at each full stop that follows a camera stop sign."""

  def __init__(self, drive: str):
    self.drive = drive
    self.odo = 0.0  # m driven
    self.t: float | None = None
    self.sign_odo: float | None = None
    self.sign_t = -1e9
    self.moved_since_stop = False
    self.stopped_since: float | None = None
    self.done_this_stop = False

  def update(self, now: float, v_ego: float, tsr_raw: bytes | None, lead_close: bool) -> bool:
    """True once per full stop that should count (the caller checks GPS, signals and known stops)."""
    if self.t is not None:
      self.odo += max(0.0, v_ego) * max(0.0, min(now - self.t, 1.0))
    self.t = now
    if tsr_raw is not None and len(tsr_raw) >= 2 and tsr_raw[0] == TSR_VERSION and tsr_raw[1] == TSR_STOP:
      self.sign_odo, self.sign_t = self.odo, now
    if v_ego >= MOVING_V:
      self.moved_since_stop = True
    if v_ego > STOP_V:
      self.stopped_since = None
      self.done_this_stop = False
      return False
    self.stopped_since = self.stopped_since if self.stopped_since is not None else now
    if self.done_this_stop or now - self.stopped_since < STOP_HOLD_S:
      return False
    self.done_this_stop = True
    approached = self.moved_since_stop
    self.moved_since_stop = False
    sign_recent = (self.sign_odo is not None and self.odo - self.sign_odo <= SIGN_WITHIN_M and
                   now - self.sign_t <= SIGN_WITHIN_S)
    if sign_recent:
      self.sign_odo = None  # one sign, one stop
    return approached and sign_recent and not lead_close
