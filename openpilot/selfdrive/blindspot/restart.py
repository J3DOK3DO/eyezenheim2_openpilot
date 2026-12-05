"""The recorder's self-restart turns the camera setting (BlindspotCam) off and, 4 s later, on again (blindspotd.py,
restart_via_manager). If the comma loses power or reboots in between (turning the car off right as the cameras
dropped), the setting stayed off: no recording at all from then on, and it looked like the setting had reset itself.

So the off-and-on leaves a note in /data/dashcam (which outlives a reboot) and clears it once the setting is back on. The
manager checks for a note left over (restore(), from process_config.py) and turns the setting back on. Nothing
heavy is imported here: the manager runs it every loop.
"""
import os
import time
from pathlib import Path

from openpilot.selfdrive.blindspot import storage

NOTE = storage.DATA_DIR / 'restart_pending'
STALE_S = 15.0  # the off-and-on takes 4 s: a note older than this was cut short


def helper_code(off_s: float, note: Path = NOTE) -> str:
  """What the restart helper runs: note, off, wait, on, note gone."""
  return "; ".join(["import time, pathlib", "from openpilot.common.params import Params", "p = Params()",
                    f"n = pathlib.Path({str(note)!r})", "n.parent.mkdir(parents=True, exist_ok=True)", "n.touch()",
                    "p.put_bool('BlindspotCam', False)", f"time.sleep({off_s})", "p.put_bool('BlindspotCam', True)",
                    "n.unlink(missing_ok=True)"])


def restore(params, note: Path = NOTE, now: float | None = None) -> bool:
  """A restart cut short (stale note): the camera setting back on. True if it did."""
  if note == NOTE:
    storage.move_old_data()  # /data/blindspot -> /data/dashcam once (the manager runs this first, at boot)
  try:
    age = (time.time() if now is None else now) - note.stat().st_mtime  # noqa: TID251  (file times are wall clock)
  except OSError:
    return False
  if age < STALE_S:
    return False  # a restart going on now
  try:
    params.put_bool("BlindspotCam", True)
    os.remove(note)
  except Exception:
    return False
  return True
