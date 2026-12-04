from datetime import UTC
from types import SimpleNamespace as NS

from openpilot.selfdrive.ui.gps_clock import FRESH_S, GpsClock

REAL = 1_796_000_000.0  # the right time (Dec 2026)
STALE = REAL - 2 * 3600 - 46 * 60  # the comma's clock after a reboot, hours behind


class _SM(dict):
  def __init__(self, svc=None, fix=True, ms=int(REAL * 1000)):
    super().__init__(gpsLocation=NS(hasFix=fix, unixTimestampMillis=ms), gpsLocationExternal=NS(hasFix=False, unixTimestampMillis=0))
    self.updated = {'gpsLocation': svc == 'gpsLocation', 'gpsLocationExternal': False}


def test_unknown_until_a_fix_then_the_gps_time_not_the_stale_clock():
  wall = [STALE]
  c = GpsClock(wall=lambda: wall[0])
  assert c.now(UTC) is None and c.now_or_system(UTC).timestamp() == STALE
  c.update(_SM('gpsLocation', fix=False))
  assert c.now(UTC) is None  # no fix yet: still unknown
  c.update(_SM('gpsLocation'))
  assert abs(c.now(UTC).timestamp() - REAL) < 1e-3
  wall[0] += 10
  assert abs(c.now(UTC).timestamp() - (REAL + 10)) < 1e-3  # keeps running from the fix


def test_after_the_fix_goes_stale_the_system_clock_that_timed_set():
  wall = [STALE]
  c = GpsClock(wall=lambda: wall[0])
  c.update(_SM('gpsLocation'))
  wall[0] = REAL + FRESH_S + 5  # timed.py set the clock from the fix; then a tunnel
  assert c.now(UTC).timestamp() == wall[0]
