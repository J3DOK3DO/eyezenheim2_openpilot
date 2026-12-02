#!/usr/bin/env python3
"""Record the jolts the comma feels while driving (potholes, bad patches, bumps) with where they happened.

Every accelerometer sample (104 a second, none skipped) goes through jolts.JoltDetector; a jolt while moving faster
than jolts.MIN_SPEED is written with the GPS position at the moment it hit (jolts.Track). Runs onroad while the
RecordPotholes setting is on. It only writes /data/media/0/potholes/jolts.jsonl; nothing here affects driving.
See jolts.py for the list/export commands.
"""
import time

from openpilot.cereal import messaging
from openpilot.common.params import Params
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.potholes import jolts

MIN_BEARING_SPEED = 2.0  # m/s: below this the GPS heading wanders
MAX_ACCURACY = 15.0  # m: a worse fix isn't good enough to place a jolt


def main():
  params = Params()
  accel = messaging.sub_sock('accelerometer', conflate=False)  # every sample: a jolt lasts a few of them
  sm = messaging.SubMaster(['gpsLocationExternal', 'carState'])
  detector = jolts.JoltDetector()
  track = jolts.Track()
  drive = time.strftime('%Y%m%d_%H%M%S')  # this process runs once per drive
  written, next_param = 0, 0.0
  enabled = True
  cloudlog.info(f"potholed: started, drive {drive}")
  while True:
    msgs = messaging.drain_sock(accel, wait_for_one=True)
    sm.update(0)
    now = time.monotonic()
    if now >= next_param:
      enabled = params.get_bool("RecordPotholes")
      next_param = now + 5.0
    if sm.updated['gpsLocationExternal']:
      gps = sm['gpsLocationExternal']
      if gps.hasFix and gps.horizontalAccuracy <= MAX_ACCURACY:
        track.add(sm.logMonoTime['gpsLocationExternal'] * 1e-9, gps.latitude, gps.longitude,
                  gps.bearingDeg if gps.speed >= MIN_BEARING_SPEED else None, gps.speed)
    v_ego = sm['carState'].vEgo if sm.seen['carState'] else 0.0
    for m in msgs:
      ev = m.accelerometer
      if ev.which() != 'acceleration' or len(ev.acceleration.v) < 3:
        continue
      hit = detector.update(m.logMonoTime * 1e-9, ev.acceleration.v)
      if hit is None or not enabled or v_ego < jolts.MIN_SPEED:
        continue
      t_hit, peak = hit
      where = track.at(t_hit)
      if where is None:
        continue  # no good GPS fix then: can't say where
      lat, lon, bearing, speed = where
      try:
        jolts.write_jolt(jolts.Jolt(lat, lon, bearing, max(v_ego, speed), peak, drive))
        written += 1
        if written <= 3 or written % 50 == 0:
          cloudlog.info(f"potholed: jolt {peak:.1f} m/s2 at {v_ego:.0f} m/s ({written} this drive)")
      except OSError as e:
        cloudlog.warning(f"potholed: can't write the jolt: {e}")


if __name__ == "__main__":
  main()
