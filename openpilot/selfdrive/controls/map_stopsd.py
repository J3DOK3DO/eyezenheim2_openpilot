#!/usr/bin/env python3
"""Map stop signs: where's the next stop sign (and traffic signal) on our road? See controls/lib/map_stops.py.

Runs onroad with MapStopSigns on; your own stops (map_stops.MY_STOPS_PATH) are reloaded when the file changes.
Once a second: our GPS position and heading -> the cached OpenStreetMap roads around
us -> MAP_STOP_PATH {"time", "stop_dist", "stop_sure", "node", "signal_dist"}, read by stop_line_assist.
Tiles around us that aren't cached yet (or are a month old) are fetched from the Overpass API on a background thread,
one at a time, with a back-off after failures, so a slow or missing network never holds anything up; until a tile
arrives there's simply no map stop (the assist then works as before).

With LearnStopSigns on it also learns stop signs as you drive (controls/lib/stop_learner.py): a full stop right after
the car's camera saw a stop sign, on two different drives, becomes one of your own stops.
"""
import secrets
import threading
import time

from openpilot.cereal import messaging
from openpilot.common.params import Params
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.controls.lib import map_stops as ms
from openpilot.selfdrive.controls.lib import stop_learner as sl

TSR_SERVICE = 'customReservedRawData1'  # honda_objectd: header (version, tsr_code) + tracked objects

RATE = 1.0  # Hz
MIN_BEARING_SPEED = 2.0  # m/s: below this the GPS heading wanders, keep the last good one
MAX_ACCURACY = 15.0  # m: a worse fix gives no map stop
NEAR_EDGE = 0.003  # deg (~300 m): also fetch the neighbouring tile when this close to its edge
FETCH_GAP = 5.0  # s between fetches
FETCH_BACKOFF = (30.0, 600.0)  # s after a failure, doubling up to the max


class TileFetcher:
  def __init__(self):
    self.wanted: list[tuple[int, int]] = []
    self.lock = threading.Lock()
    self.updated = threading.Event()  # a tile was saved: reload the map
    self.failures = 0
    threading.Thread(target=self._run, daemon=True).start()

  def want(self, tiles: list[tuple[int, int]]) -> None:
    with self.lock:
      self.wanted = tiles

  def _run(self) -> None:
    import requests
    while True:
      with self.lock:
        todo = [t for t in self.wanted if ms.tile_stale(ms.load_tile(t))]
      if not todo:
        time.sleep(1.0)
        continue
      tile = todo[0]
      try:
        r = requests.post(ms.OVERPASS_URL, data={'data': ms.overpass_query(tile)}, timeout=90,
                          headers={'User-Agent': 'openpilot-fork map_stopsd (stop signs, cached per tile)'})
        r.raise_for_status()
        data = ms.compact_tile(r.json())
        ms.save_tile(tile, data)
        cloudlog.info(f"map_stopsd: tile {tile}: {len(data['ways'])} roads, {len(data['stops'])} stops/signals")
        self.failures = 0
        self.updated.set()
        time.sleep(FETCH_GAP)
      except Exception as e:
        self.failures += 1
        wait = min(FETCH_BACKOFF[0] * 2 ** (self.failures - 1), FETCH_BACKOFF[1])
        cloudlog.warning(f"map_stopsd: fetching tile {tile} failed ({e}), retrying in {wait:.0f} s")
        time.sleep(wait)


def tiles_around(lat: float, lon: float) -> list[tuple[int, int]]:
  out = [ms.tile_of(lat, lon)]
  for dlat in (-NEAR_EDGE, 0.0, NEAR_EDGE):
    for dlon in (-NEAR_EDGE, 0.0, NEAR_EDGE):
      t = ms.tile_of(lat + dlat, lon + dlon)
      if t not in out:
        out.append(t)
  return out


def my_stops_mtime() -> float:
  try:
    return ms.MY_STOPS_PATH.stat().st_mtime
  except OSError:
    return 0.0


def map_points(road_map, lat: float, lon: float, kind: str, within: float = 200.0) -> list[tuple[float, float]]:
  """OpenStreetMap stop signs ('stop') or traffic signals ('signal') near us, as (lat, lon)."""
  out = []
  if road_map is None:
    return out
  for node, st in road_map.stops.items():
    if st.get('k') == kind and node in road_map.nodes:
      la, lo = road_map.nodes[node][:2]
      if sl.dist_m(lat, lon, la, lo) <= within:
        out.append((la, lo))
  return out


def learn_stop(sm, learner: sl.StopLearner, road_map, bearing: float | None) -> None:
  """A full stop after a camera stop sign: count it (the checks that need GPS and the map are here)."""
  gps = sm['gpsLocationExternal']
  if bearing is None or not sm.seen['gpsLocationExternal'] or not gps.hasFix or gps.horizontalAccuracy > sl.MAX_ACCURACY:
    cloudlog.info("map_stopsd: stop after a stop sign, not learned: no good GPS fix")
    return
  lat, lon = gps.latitude, gps.longitude
  if sl.signal_near(lat, lon, map_points(road_map, lat, lon, 'signal')):
    cloudlog.info("map_stopsd: stop after a stop sign, not learned: traffic signal nearby")
    return
  mine = road_map.my_stops if road_map is not None else ms.load_my_stops()
  if sl.known_near(lat, lon, bearing, mine, map_points(road_map, lat, lon, 'stop')):
    return  # already known
  result = sl.record_sighting(lat, lon, bearing, learner.drive)
  cloudlog.info(f"map_stopsd: stop sign sighting at {lat:.6f}, {lon:.6f} heading {bearing:.0f}: {result}")


def main():
  params = Params()
  sm = messaging.SubMaster(['gpsLocationExternal', 'carState', 'radarState', 'modelV2', TSR_SERVICE])
  learner = sl.StopLearner(drive=secrets.token_hex(4))  # one id per drive (map_stopsd runs onroad only)
  fetcher = TileFetcher()
  road_map: ms.RoadMap | None = None
  loaded: list[tuple[int, int]] = []
  bearing: float | None = None
  mine_mtime = -1.0
  params_learn = params.get_bool("LearnStopSigns")
  next_report = 0.0
  next_t = time.monotonic()
  while True:
    sm.update(100)
    now = time.monotonic()
    if sm.seen['carState'] and params_learn:
      lead = sm['radarState'].leadOne if sm.seen['radarState'] else None
      lead_close = bool(lead is not None and lead.status and lead.dRel < sl.LEAD_NEAR_M)
      tsr = bytes(sm[TSR_SERVICE]) if sm.updated[TSR_SERVICE] else None
      if learner.update(now, sm['carState'].vEgo, tsr, lead_close):
        try:
          learn_stop(sm, learner, road_map, bearing)
        except Exception:
          cloudlog.exception("map_stopsd: learning a stop failed")
    if now < next_t:
      continue
    params_learn = params.get_bool("LearnStopSigns")
    next_t = now + 1.0 / RATE
    if not params.get_bool("MapStopSigns"):
      continue
    gps = sm['gpsLocationExternal']
    if not sm.seen['gpsLocationExternal'] or not gps.hasFix or gps.horizontalAccuracy > MAX_ACCURACY:
      continue
    speed = sm['carState'].vEgo if sm.seen['carState'] else gps.speed
    if speed >= MIN_BEARING_SPEED:
      bearing = gps.bearingDeg
    if bearing is None:
      continue
    tiles = tiles_around(gps.latitude, gps.longitude)
    fetcher.want(tiles)
    mtime = my_stops_mtime()
    if road_map is None or set(tiles) != set(loaded) or fetcher.updated.is_set() or mtime != mine_mtime:
      fetcher.updated.clear()
      data = [d for d in (ms.load_tile(t) for t in tiles) if d is not None]
      road_map, loaded, mine_mtime = ms.RoadMap(data, ms.load_my_stops()), tiles, mtime
    try:
      model_xy = None
      if sm.seen['modelV2'] and sm.alive['modelV2']:
        pos = sm['modelV2'].position
        model_xy = list(zip(pos.x, pos.y, strict=False))  # follows bends, for your own stops when the map has no road
      stop, signal = road_map.stops_ahead(gps.latitude, gps.longitude, bearing, model_xy=model_xy)
    except Exception:
      cloudlog.exception("map_stopsd: matching failed")
      stop, signal = None, None
    ms.write_status(stop, signal)
    if now >= next_report or (stop is not None and stop.dist < 150):  # for drive logs: what the map saw
      next_report = now + 30.0
      cached = sum(ms.load_tile(t) is not None for t in tiles)
      on_road = road_map.match(gps.latitude, gps.longitude, bearing) is not None
      cloudlog.info(f"map_stopsd: tiles {cached}/{len(tiles)} cached, {len(road_map.my_stops)} own stops, "
                    f"on a road: {on_road}, stop ahead: {None if stop is None else f'{stop.dist:.0f} m ({stop.node})'}, "
                    f"signal ahead: {None if signal is None else f'{signal:.0f} m'}, fetch failures: {fetcher.failures}")


if __name__ == "__main__":
  main()
