#!/usr/bin/env python3
"""Record the jolts the comma feels while driving (potholes, bad patches, bumps) with where they happened.

Every accelerometer sample (104 a second, none skipped) goes through jolts.JoltDetector; a jolt while moving faster
than jolts.RECORD_MIN_SPEED is written with the GPS position at the moment it hit (jolts.Track). With each GPS fix,
jolts.Warner looks for a known spot (felt on 3+ drives) 5-7 s ahead and leaves a note for the narrator to say
"Pothole ahead." With SharePotholes on, other commas' spots (share.py, synced in the background at the start of the
drive) warn too. Where each drive starts and ends is noted locally (jolts.ENDS_PATH): within jolts.HOME_QUIET_M of those
places nothing is recorded or warned about, and nothing within share.PRIVATE_RADIUS is shared. Runs onroad while
the RecordPotholes setting is on. It only writes files; nothing here affects driving.
See jolts.py for the list/export commands.
"""
import threading
import time
from collections import deque

from openpilot.cereal import messaging
from openpilot.common.params import Params
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.potholes import jolts, share

MIN_BEARING_SPEED = 2.0  # m/s: below this the GPS heading wanders
MAX_ACCURACY = 15.0  # m: a worse fix isn't good enough to place a jolt


def slowed_before(speeds, t_hit: float, window: float = 4.0) -> float | None:
  """How much we slowed down in the few seconds before t_hit (the fastest then minus the speed at the hit), m/s."""
  before = [v for t, v in speeds if t_hit - window <= t <= t_hit - 0.3]
  at = [v for t, v in speeds if abs(t - t_hit) <= 0.2]
  if not before or not at:
    return None
  return max(0.0, max(before) - at[-1])


def lane_offset(model) -> float | None:
  """m from the center of our lane (from the lane lines either side, where the car is now), None without both seen."""
  try:
    lines, probs = model.laneLines, model.laneLineProbs
    if len(lines) < 3 or len(probs) < 3 or min(probs[1], probs[2]) < 0.5:
      return None
    return (lines[1].y[0] + lines[2].y[0]) / 2.0
  except (AttributeError, IndexError):
    return None


def main():
  params = Params()
  accel = messaging.sub_sock('accelerometer', conflate=False)  # every sample: a jolt lasts a few of them
  sm = messaging.SubMaster(['gpsLocationExternal', 'carState', 'modelV2'])
  detector = jolts.JoltDetector()
  track = jolts.Track()
  # nothing recorded or warned about within jolts.HOME_QUIET_M of where drives start or end (home, work...)
  quiet = jolts.ends_places(jolts.read_ends())
  own_spots = jolts.away_from(jolts.spots(jolts.read_jolts()) + jolts.reported_spots(), quiet)  # the map, your reports
  sharing = params.get_bool("SharePotholes")
  sid = share.device_id() if sharing else None
  warner = jolts.Warner(own_spots + (jolts.away_from(share.load_shared(own_id=sid), quiet) if sharing else []))
  watcher = jolts.PassWatcher(warner.spots + [s for s in own_spots if s not in warner.spots])  # smooth passes clear
  recent_hits: deque[tuple[float, float, float]] = deque(maxlen=50)  # (t, lat, lon) of this drive's last jolts
  cloudlog.info(f"potholed: {len(warner.spots)} known spot(s) to warn about")
  synced = threading.Event()
  if sharing and share.configured():
    def do_sync():
      try:
        ok, n = share.sync()
        cloudlog.info(f"potholed: shared {n} spot(s), sync {'done' if ok else 'failed'}")
      except Exception as e:
        cloudlog.warning(f"potholed: sharing failed: {e!r}")
      synced.set()
    threading.Thread(target=do_sync, daemon=True).start()
  drive = time.strftime('%Y%m%d_%H%M%S')  # this process runs once per drive
  written, next_param = 0, 0.0
  jolts.close_last_drive(drive)  # the previous drive's last position is where it ended
  started_at = None  # this drive's first good fix (home, work...), kept out of sharing
  next_last_fix = 0.0
  speeds: deque[tuple[float, float]] = deque(maxlen=600)  # (t, v_ego) for the last few seconds: slowing for a bump
  enabled = True
  cloudlog.info(f"potholed: started, drive {drive}")
  while True:
    msgs = messaging.drain_sock(accel, wait_for_one=True)
    sm.update(0)
    now = time.monotonic()
    if now >= next_param:
      enabled = params.get_bool("RecordPotholes")
      next_param = now + 5.0
    if synced.is_set():  # everyone's spots just came in: watch for them too
      synced.clear()
      warner = jolts.Warner(own_spots + jolts.away_from(share.load_shared(own_id=sid), quiet))
      watcher = jolts.PassWatcher(warner.spots + [s for s in own_spots if s not in warner.spots])
      cloudlog.info(f"potholed: {len(warner.spots)} known spot(s) to warn about, with shared ones")
    if sm.updated['gpsLocationExternal']:
      gps = sm['gpsLocationExternal']
      if gps.hasFix and gps.horizontalAccuracy <= MAX_ACCURACY:
        bearing = gps.bearingDeg if gps.speed >= MIN_BEARING_SPEED else None
        if started_at is None:
          started_at = (gps.latitude, gps.longitude)
          jolts.write_end(drive, 'start', gps.latitude, gps.longitude)
          quiet.append(started_at)  # somewhere new (a first drive from here): quiet around it from now on
        if now >= next_last_fix:  # becomes this drive's end, at the next start
          jolts.save_last_fix(drive, gps.latitude, gps.longitude)
          next_last_fix = now + 5.0
        track.add(sm.logMonoTime['gpsLocationExternal'] * 1e-9, gps.latitude, gps.longitude, bearing, gps.speed)
        if enabled:
          cs = sm['carState']
          for i, t_at, verdict in watcher.update(gps.latitude, gps.longitude, bearing, gps.speed, now,
                                                 steered=bool(cs.steeringPressed),
                                                 blinker=bool(cs.leftBlinker or cs.rightBlinker),
                                                 lane_offset=lane_offset(sm['modelV2']) if sm.seen['modelV2'] else None):
            spot = watcher.spots[i]
            jolted = any(t >= t_at - 3.0 and jolts.distance_m(spot.lat, spot.lon, la, lo) <= jolts.PASS_JOLT_M
                         for t, la, lo in recent_hits)
            outcome = 'hit' if jolted else ('smooth' if verdict == 'clean' else verdict)
            cloudlog.info(f"potholed: passed a known pothole: {outcome}")
            if jolts.passed(spot, outcome):
              cloudlog.info(f"potholed: drove over a known {spot.source} pothole smoothly {jolts.SMOOTH_PASSES} times: cleared")
        if enabled:
          for w in warner.update(gps.latitude, gps.longitude, bearing, gps.speed, now):
            jolts.write_warning(w, time.monotonic())
            cloudlog.info(f"potholed: {w.kind} ahead, {w.count} spot(s) from {w.dist:.0f} m")
    v_ego = sm['carState'].vEgo if sm.seen['carState'] else 0.0
    if sm.updated['carState']:
      speeds.append((sm.logMonoTime['carState'] * 1e-9, v_ego))
    for m in msgs:
      ev = m.accelerometer
      if ev.which() != 'acceleration' or len(ev.acceleration.v) < 3:
        continue
      hit = detector.update(m.logMonoTime * 1e-9, ev.acceleration.v)
      if hit is None or not enabled or v_ego < jolts.RECORD_MIN_SPEED:
        continue
      t_hit, peak = hit.t, hit.peak
      where = track.at(t_hit)
      if where is None:
        continue  # no good GPS fix then: can't say where
      lat, lon, bearing, speed = where
      if jolts.near_place(lat, lon, quiet):
        continue  # by home, work or wherever drives start and end: not recorded
      try:
        jolts.write_jolt(jolts.Jolt(lat, lon, bearing, max(v_ego, speed), peak, drive, up_first=hit.up_first,
                                    dur=hit.dur, slowed=slowed_before(speeds, t_hit)))
        written += 1
        recent_hits.append((time.monotonic(), lat, lon))
        if written <= 3 or written % 50 == 0:
          cloudlog.info(f"potholed: jolt {peak:.1f} m/s2 at {v_ego:.0f} m/s ({written} this drive)")
      except OSError as e:
        cloudlog.warning(f"potholed: can't write the jolt: {e}")


if __name__ == "__main__":
  main()
