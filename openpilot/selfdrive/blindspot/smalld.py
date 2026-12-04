"""The dashcam's background worker (dashcam.py): every CHECK_EVERY_S, on the card (only if the recorder has it
mounted: this never mounts it) and on the comma's own storage, it turns each finished recorded minute into the HD
and LowRes videos, joins every five LowRes minutes into an Upload video and, while the comma is online (any Wi-Fi, a
phone hotspot too) with rclone set up, uploads those to Google Drive.

It also works out the time of day for naming the videos (GPS, else the internet, like the narrator's clock): after a
reboot the comma's clock can be weeks off, and the minutes wait for the real time.

Runs onroad and off while BlindspotSmall ("google drive") is on. Not tied to BlindspotCam: the recorder restarts
itself by switching that off for 4 s.
"""
import os
import time

from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.blindspot import dashcam, small, storage, upload

CHECK_EVERY_S = 15.0


def online(sm) -> bool:
  from openpilot.cereal import log
  ds = sm['deviceState']
  return bool(sm.seen['deviceState'] and ds.networkType != log.DeviceState.NetworkType.none)


def too_hot(sm) -> bool:
  try:
    return bool(sm.seen['deviceState'] and sm['deviceState'].maxTempC >= small.HOT_C)
  except (AttributeError, KeyError):
    return False


def run_once(sm, roots=None, offset=None, process=None) -> tuple[int, int | None]:
  """One pass: (minutes made, Upload videos uploaded (None: nothing waiting / not online))."""
  if not small.enabled():
    return 0, None
  process = process or dashcam.process
  roots = dashcam.roots() if roots is None else roots
  is_online, hot, configured = online(sm), too_hot(sm), upload.configured()
  made, sent = 0, None
  for root in roots:
    if root != dashcam.INTERNAL_ROOT and not root.is_dir():
      continue
    try:  # one place failing (the card dropping out) mustn't stop the other
      m, s = process(root, offset, final=False, online=is_online, hot=hot, configured=configured)
      dashcam.trim(root, on_card=root != dashcam.INTERNAL_ROOT)
    except OSError as e:
      cloudlog.warning(f"dashcam: {root} skipped: {e}")
      continue
    made += m
    if s is not None:
      sent = (sent or 0) + s
  return made, sent


def main() -> None:
  from openpilot.cereal import messaging
  from openpilot.selfdrive.ui.gps_clock import GpsClock
  try:
    os.nice(15)  # well behind driving
  except OSError:
    pass
  if not small.have_encoder():
    cloudlog.warning("dashcam: no H.264 encoder (PyAV with libx264): no LowRes videos")
  sm = messaging.SubMaster(['deviceState', 'gpsLocation', 'gpsLocationExternal'])
  clock = GpsClock()
  dashcam.INTERNAL_ROOT.mkdir(parents=True, exist_ok=True)
  next_check = time.monotonic() + 5.0
  while True:
    sm.update(1000)
    clock.update(sm)
    if time.monotonic() >= next_check:
      try:
        ts = clock.timestamp()
        offset = None if ts is None else ts - time.monotonic()
        if offset is not None:
          dashcam.write_clock(offset)  # for the finish at park too
        else:
          offset = dashcam.clock_offset()
        for gone in dashcam.remove_old_layout(storage.is_mounted()):
          cloudlog.info(f"dashcam: removed the old recordings in {gone}")
        made, sent = run_once(sm, offset=offset)
        if made or sent:
          cloudlog.info(f"dashcam: made {made} minutes, uploaded {sent or 0}")
      except Exception as e:  # never crash: try again next time
        cloudlog.exception(f"dashcam: {e}")
      next_check = time.monotonic() + CHECK_EVERY_S


if __name__ == '__main__':
  main()
