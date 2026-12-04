"""The time of day from GPS (or the internet), for the narrator and the on-screen clock.

After a reboot the comma's clock can be hours off until it gets a GPS fix or internet time (it said "It's 12:36"
at 3:22). timed.py sets the system clock from GPS, but only once there's a fix, and the greeting comes as soon as
openpilot has loaded. So the time comes from the GPS fix itself while there is a recent one, else from the system
clock once a fix this boot has set it, and before any fix, from the internet: the phone hotspot is up within
seconds, long before a GPS fix, and any web server's reply carries the time (its Date header). Until one of those,
it's unknown (None): the narrator leaves the time out rather than say a wrong one, and says it once it's known.
"""
import threading
import time
from datetime import datetime, tzinfo
from email.utils import parsedate_to_datetime

SERVICES = ('gpsLocation', 'gpsLocationExternal')  # the comma's own GPS, or a u-blox
FRESH_S = 30.0  # a fix this recent gives the time directly
MIN_MS = 1_600_000_000_000  # a fix's time before 2020 is not a real time yet
NET_URLS = ('https://api.open-meteo.com/', 'https://www.google.com/')  # the narrator's weather server, then a spare
NET_EVERY_S = 10.0  # between tries while offline
NET_TRIES = 60  # ~10 minutes, then give up until the next boot (GPS will have it by then)


def http_date(url: str, timeout: float = 4.0) -> float | None:
  """The server's time from its reply's Date header (to the second), or None."""
  import requests
  r = requests.head(url, timeout=timeout, allow_redirects=False)
  date = r.headers.get('Date')
  return parsedate_to_datetime(date).timestamp() + 0.5 if date else None  # +0.5: the header drops the fraction


class GpsClock:
  def __init__(self, wall=time.time, fetch=http_date):  # noqa: TID251  (the time of day is wall clock, by design)
    self._wall = wall
    self._fetch = fetch  # None: no internet time (tests)
    self._net_offset: float | None = None  # internet time minus the system clock
    self._net_thread: threading.Thread | None = None
    self._offset: float | None = None  # GPS time minus the system clock, at the last fix
    self._fix_at: float | None = None  # system clock then
    self.set = False  # a fix seen this boot: timed.py has set the system clock from it

  def update(self, sm) -> None:
    if self._fetch is not None and self._net_thread is None:  # once per boot, in the background
      self._net_thread = threading.Thread(target=self._net_run, daemon=True, name="gps_clock_net")
      self._net_thread.start()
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
    if self._net_offset is not None:
      return now + self._net_offset
    return None

  def net_once(self) -> bool:
    """One try at the internet time: True once it has it."""
    for url in NET_URLS:
      try:
        t0 = self._wall()
        ts = self._fetch(url)
        t1 = self._wall()
      except Exception:
        continue
      if ts is not None and ts * 1000 >= MIN_MS:
        self._net_offset = ts - (t0 + t1) / 2
        return True
    return False

  def _net_run(self) -> None:
    for _ in range(NET_TRIES):
      if self.set or self.net_once():
        return  # GPS has it, or the internet did
      time.sleep(NET_EVERY_S)

  def now(self, tz: tzinfo) -> datetime | None:
    ts = self.timestamp()
    return None if ts is None else datetime.fromtimestamp(ts, tz)

  def now_or_system(self, tz: tzinfo) -> datetime:
    """For the on-screen clock, which always shows something: the system clock until GPS knows better."""
    return self.now(tz) or datetime.fromtimestamp(self._wall(), tz)


gps_clock = GpsClock()

