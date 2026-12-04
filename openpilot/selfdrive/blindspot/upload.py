"""Google Drive (rclone) for the dashcam: where rclone and its sign-in are.

Only the 5-minute Upload videos go up (dashcam.py, smalld.py), into Comma-Dashcam/<Camera>/; the HD videos stay on
the card. Set up once (README, "Upload to Google Drive"): rclone at RCLONE and its config, with a remote named
REMOTE, at CONFIG. To stop uploading, turn off "google drive" (BlindspotSmall), delete CONFIG, or put a file named
`off` next to it.
"""
import os
from pathlib import Path


RCLONE_DIR = Path('/data/rclone')
RCLONE = RCLONE_DIR / 'rclone'
CONFIG = RCLONE_DIR / 'rclone.conf'
REMOTE = 'gdrive'


def configured(rclone: Path = RCLONE, config: Path = CONFIG, remote: str = REMOTE) -> bool:
  """rclone is there and its config has the remote: uploading is possible."""
  try:
    if not (os.access(rclone, os.X_OK) and config.is_file()) or (config.parent / 'off').exists():
      return False
    return f'[{remote}]' in config.read_text()
  except OSError:
    return False


def _rclone_opts(config: Path) -> list[str]:
  return ['--config', str(config), '--retries', '3', '--low-level-retries', '10', '--stats', '0',
          '--log-level', 'NOTICE']


