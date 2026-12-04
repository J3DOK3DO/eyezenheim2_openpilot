"""The time of day from GPS, for the narrator and the on-screen clock.

After a reboot the comma's clock can be hours off until it gets a GPS fix or internet time (it said "It's 12:36"
at 3:22). timed.py sets the system clock from GPS, but only once there's a fix, and the greeting comes as soon as
openpilot has loaded. So the time comes from the GPS fix itself while there is a recent one, else from the system
clock once a fix this boot has set it, and until then it's unknown (None): the narrator leaves the time out rather
than say a wrong one, and says it once it's known.
"""
import time
from datetime import datetime, tzinfo

SERVICES = ('gpsLocation', 'gpsLocationExternal')  # the comma's own GPS, or a u-blox
FRESH_S = 30.0  # a fix this recent gives the time directly
MIN_MS = 1_600_000_000_000  # a fix's time before 2020 is not a real time yet


class GpsClock:
  def __init__(self, wall=time.time):  # noqa: TID251  (the time of day is wall clock, by design)
    self._wall = wall
    self._offset: float | None = None  # GPS time minus the system clock, at the last fix
    self._fix_at: float | None = None  # system clock then
    self.set = False  # a fix seen this boot: timed.py has set the system clock from it

  def update(self, sm) -> None:
    for svc in SERVICES:
      try:
        if not sm.updated[svc]:
          continue
        gps = sm[svc]
        ms = int(gps.unixTimestampMillis)
        if not gps.hasFix or ms < MIN_MS:
          continue
      except (KeyError, AttributeError):
        continue
      now = self._wall()
      self._offset, self._fix_at, self.set = ms / 1000.0 - now, now, True

  def timestamp(self) -> float | None:
    now = self._wall()
    if self._fix_at is not None and 0 <= now - self._fix_at < FRESH_S:
      return now + self._offset
    if self.set:
      return now
    return None

  def now(self, tz: tzinfo) -> datetime | None:
    ts = self.timestamp()
    return None if ts is None else datetime.fromtimestamp(ts, tz)

  def now_or_system(self, tz: tzinfo) -> datetime:
    """For the on-screen clock, which always shows something: the system clock until GPS knows better."""
    return self.now(tz) or datetime.fromtimestamp(self._wall(), tz)


gps_clock = GpsClock()

