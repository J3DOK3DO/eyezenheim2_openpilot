"""Make the dashcam's small videos every 5 minutes and upload them whenever there's internet (small.py).

Runs onroad and off (manager: BlindspotCam and BlindspotSmall on). Every CHECK_EVERY_S, only while the comma is
online (any Wi-Fi, a phone hotspot too), it looks in the comma's own storage and on the card (only if the recorder
already has it mounted: this never mounts it), makes the small videos that are ready and, if rclone is set up, sends
them up. Offline nothing is made: minutes recorded offline get their small videos once the internet is back, as
long as the drive hasn't been joined yet (parking joins it; joining offline makes none).  It
never touches the full videos (they stay on the card, never uploaded).
"""
import os
import time

from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.blindspot import small, stitch, storage, upload

CHECK_EVERY_S = 30.0


def online(sm) -> bool:
  from openpilot.cereal import log
  ds = sm['deviceState']
  return bool(sm.seen['deviceState'] and ds.networkType != log.DeviceState.NetworkType.none)


def too_hot(sm) -> bool:
  try:
    return bool(sm.seen['deviceState'] and sm['deviceState'].maxTempC >= small.HOT_C)
  except (AttributeError, KeyError):
    return False


def run_once(sm, places=None) -> tuple[int, int | None]:
  """One pass: (small videos made, uploaded (None: nothing waiting / not online))."""
  if not small.enabled():
    return 0, None
  places = upload.places(None) if places is None else places
  if not online(sm):
    return 0, None  # made only with internet, to go straight up: no CPU or heat spent on them offline
  hot = too_hot(sm)
  made = 0
  # joining (stitch.py) makes a drive's last small video itself, and joining trips briefly renames whole drives to look
  # like 1-minute files: leave the folders alone while it runs
  for place in ([] if stitch.stitch_running() else places):
    try:
      recs = storage.recording_dirs(place)
    except OSError as e:
      cloudlog.warning(f"blindspot smalld: can't list {place}: {e}")
      continue
    for rec in recs:
      try:  # one bad folder (joined or deleted meanwhile, the card dropping out) mustn't stop the rest or the uploads
        if stitch.segments(rec):
          new = small.make(rec, final=not stitch.being_recorded(rec, small.ACTIVE_S), hot=hot)
          made += len(new)
          if new and upload.configured():
            small.upload_waiting(place)  # up as soon as made, not after every folder's (a long wait with a backlog)
      except OSError as e:
        cloudlog.warning(f"blindspot smalld: {rec.name} skipped: {e}")
  sent = None
  if upload.configured():  # online: checked above
    for place in places:
      try:
        n = small.upload_waiting(place)
      except OSError as e:
        cloudlog.warning(f"blindspot smalld: uploads from {place} skipped: {e}")
        continue
      if n is not None:
        sent = (sent or 0) + n
  return made, sent


def main() -> None:
  from openpilot.cereal import messaging
  try:
    os.nice(15)  # well behind driving
  except OSError:
    pass
  if not small.have_encoder():
    cloudlog.warning("blindspot smalld: no H.264 encoder (PyAV with libx264): no small videos")
  sm = messaging.SubMaster(['deviceState'])
  next_check = time.monotonic() + CHECK_EVERY_S
  while True:
    sm.update(1000)
    if time.monotonic() >= next_check:
      try:
        made, sent = run_once(sm)
        if made or sent:
          cloudlog.info(f"blindspot smalld: made {made}, uploaded {sent or 0}")
      except Exception as e:  # never crash: try again next time
        cloudlog.exception(f"blindspot smalld: {e}")
      next_check = time.monotonic() + CHECK_EVERY_S


if __name__ == '__main__':
  main()
