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
  c = GpsClock(wall=lambda: wall[0], fetch=None)
  assert c.now(UTC) is None and c.now_or_system(UTC).timestamp() == STALE
  c.update(_SM('gpsLocation', fix=False))
  assert c.now(UTC) is None  # no fix yet: still unknown
  c.update(_SM('gpsLocation'))
  assert abs(c.now(UTC).timestamp() - REAL) < 1e-3
  wall[0] += 10
  assert abs(c.now(UTC).timestamp() - (REAL + 10)) < 1e-3  # keeps running from the fix


def test_after_the_fix_goes_stale_the_system_clock_that_timed_set():
  wall = [STALE]
  c = GpsClock(wall=lambda: wall[0], fetch=None)
  c.update(_SM('gpsLocation'))
  wall[0] = REAL + FRESH_S + 5  # timed.py set the clock from the fix; then a tunnel
  assert c.now(UTC).timestamp() == wall[0]


def test_before_a_fix_the_internet_time_then_gps_wins():
  wall = [STALE]
  tried = []

  def fetch(url):
    tried.append(url)
    if 'open-meteo' in url:
      raise OSError("no internet yet")
    return REAL
  c = GpsClock(wall=lambda: wall[0], fetch=fetch)
  assert c.now(UTC) is None
  assert c.net_once() and len(tried) == 2  # the first server failed, the spare answered
  assert abs(c.now(UTC).timestamp() - REAL) < 1e-3
  c.update(_SM('gpsLocation', ms=int((REAL + 2) * 1000)))  # GPS (a little different) takes over
  assert abs(c.now(UTC).timestamp() - (REAL + 2)) < 1e-3


def test_http_date_reads_the_date_header(monkeypatch):
  import requests

  from openpilot.selfdrive.ui import gps_clock
  monkeypatch.setattr(requests, 'head', lambda url, **kw: NS(headers={'Date': 'Fri, 04 Dec 2026 11:22:00 GMT'}))
  assert gps_clock.http_date('https://example.com/') == 1796383320.5
