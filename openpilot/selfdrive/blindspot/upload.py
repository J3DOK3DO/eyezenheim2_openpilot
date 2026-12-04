"""Google Drive (rclone) for the dashcam: where rclone and its sign-in are, and how drives are named there.

Only the small videos go up (small.py, smalld.py): the full HD videos stay on the card and are never uploaded.
Set up once (README, "Upload to Google Drive"): rclone at RCLONE and its config, with a remote named REMOTE, at
CONFIG. Uploads go into <REMOTE>:<FOLDER>/<drive start>/small/. To stop uploading, turn off "dashcam quick upload"
(BlindspotSmall), delete CONFIG, or put a file named `off` next to it.
"""
import os
import re
import time
from pathlib import Path

from openpilot.selfdrive.blindspot import storage

RCLONE_DIR = Path('/data/rclone')
RCLONE = RCLONE_DIR / 'rclone'
CONFIG = RCLONE_DIR / 'rclone.conf'
REMOTE = 'gdrive'
FOLDER = 'comma-dashcam'
VIDEO = re.compile(r'^drive_\d{6}(_[a-z]+)?(_\d+)?\.avi$')  # joined videos: drive_<time>[_<camera>][_<part>].avi
_STARTED = re.compile(r'(\d{8})_(\d{6})$')  # rec_<count>--20261202_093006, or the older rec_20261202_093006


def configured(rclone: Path = RCLONE, config: Path = CONFIG, remote: str = REMOTE) -> bool:
  """rclone is there and its config has the remote: uploading is possible."""
  try:
    if not (os.access(rclone, os.X_OK) and config.is_file()) or (config.parent / 'off').exists():
      return False
    return f'[{remote}]' in config.read_text()
  except OSError:
    return False


def video_name(rec_name: str, video: str, fallback: float | None = None) -> str:
  """What a joined video is called on Drive: when the drive started, then camera and part if any.
  rec_00000024--20261202_093006 + drive_093006_left_2.avi -> 2026-12-02_09-30-06_left_2.avi. A folder started before
  the clock was set and never dated (--unsynced) uses `fallback` if given, else keeps the folder in the name."""
  rest = VIDEO.match(video)
  tail = ''.join(g for g in rest.groups() if g) if rest else ''
  m = _STARTED.search(rec_name)
  if m:
    d, t = m.groups()
    stamp = f"{d[:4]}-{d[4:6]}-{d[6:]}_{t[:2]}-{t[2:4]}-{t[4:]}"
  elif fallback is not None:
    stamp = time.strftime('%Y-%m-%d_%H-%M-%S', time.localtime(fallback))
  else:
    stamp = f"{rec_name}_{Path(video).stem}"
    tail = ''
  return f"{stamp}{tail}.avi"


def _rclone_opts(config: Path) -> list[str]:
  return ['--config', str(config), '--retries', '3', '--low-level-retries', '10', '--stats', '0',
          '--log-level', 'NOTICE']


def places(out_dir: Path | None, card_mounted: bool | None = None) -> list[Path]:
  """Where recordings are: the folder given (where this drive was recorded) first, then the card if it's mounted, then
  the comma's own storage, each once. Drives recorded without the card stay on the comma and go up too."""
  mounted = storage.is_mounted() if card_mounted is None else card_mounted
  out = [out_dir] if out_dir is not None else []
  for d in ([storage.MOUNT_POINT / storage.CARD_SUBDIR] if mounted else []) + [storage.INTERNAL_DIR]:
    if d not in out and d.is_dir():
      out.append(d)
  return out
