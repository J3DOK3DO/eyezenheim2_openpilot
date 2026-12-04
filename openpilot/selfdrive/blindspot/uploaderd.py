"""Upload the dashcam's drives to Google Drive whenever the comma is parked (offroad) on home Wi-Fi.

blindspotd only starts an upload at the moment you park (or the car turns off), and only if the comma is on home
Wi-Fi right then. Driving on a phone hotspot (metered), the comma is usually still on it when you park, so nothing
went up and nothing tried again later. This runs while the car is off (manager: BlindspotCam and BlindspotUpload
on, offroad) and every few minutes, on unmetered Wi-Fi with something waiting, joins and uploads it (stitch.py
--upload): the comma's own storage, and the card (mounted for it and unmounted after, unless sentry mode has it).
"""
import subprocess
import sys
import time

from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.blindspot import stitch, storage, upload

CHECK_EVERY_S = 300.0  # between checks (the first one a minute after the car turns off)
FIRST_CHECK_S = 60.0
ACTIVE_S = 120.0  # a folder written to this recently is still being recorded (sentry): left for later


def on_home_wifi(sm) -> bool:
  """Wi-Fi that isn't metered (a phone hotspot is)."""
  from openpilot.cereal import log
  ds = sm['deviceState']
  return bool(sm.seen['deviceState'] and ds.networkType == log.DeviceState.NetworkType.wifi and not ds.networkMetered)


def unjoined(out_dir) -> bool:
  """A finished recording whose 1-minute pieces haven't been joined yet."""
  return any(stitch.segments(r) and not stitch.being_recorded(r, ACTIVE_S) for r in storage.recording_dirs(out_dir))


def waiting(dirs) -> bool:
  return any(upload.pending(d, active_s=ACTIVE_S) or unjoined(d) for d in dirs if d.is_dir())


def run_once(sm) -> bool | None:
  """One check: join and upload if it's the time and place. True: uploaded something; None: nothing to do."""
  if not (on_home_wifi(sm) and upload.enabled() and upload.configured()) or stitch.stitch_running():
    return None
  had_card = storage.is_mounted()  # sentry mode recording to it: leave it mounted
  card = None if had_card else storage.mount_card()
  try:
    dirs = upload.places(None)
    if not waiting(dirs):
      return None
    out_dir = (storage.MOUNT_POINT / storage.CARD_SUBDIR) if (card or had_card) else storage.INTERNAL_DIR
    cmd = [sys.executable, '-m', 'openpilot.selfdrive.blindspot.stitch', str(out_dir), '--skip-active', str(ACTIVE_S),
           '--upload'] + (['--unmount'] if card else [])
    cloudlog.info(f"blindspot uploaderd: parked on home Wi-Fi with drives waiting: {' '.join(cmd[2:])}")
    card = None  # stitch.py unmounts it when done
    return subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0
  finally:
    if card is not None:
      storage.unmount_card()


def main() -> None:
  from openpilot.cereal import messaging
  sm = messaging.SubMaster(['deviceState'])
  next_check = time.monotonic() + FIRST_CHECK_S
  while True:
    sm.update(1000)
    if time.monotonic() >= next_check:
      try:
        run_once(sm)
      except Exception as e:  # never crash: try again next time
        cloudlog.exception(f"blindspot uploaderd: {e}")
      next_check = time.monotonic() + CHECK_EVERY_S


if __name__ == '__main__':
  main()
