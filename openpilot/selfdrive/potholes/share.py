"""Share freeway potholes with other commas through a shared Google Drive folder.

Each comma keeps one small file in the shared folder, <REMOTE>:pothole-map/spots_<id>.json: its confirmed rough
spots on freeways only. A spot goes in when it was felt on 2+ drives, with hits at SHARE_MIN_SPEED (50 mph) or more
(that's freeways and expressways: neighborhood streets, parking lots and the roads around home never go in) and the
last hit within SHARE_MAX_AGE_DAYS (fixed potholes fade out). Only where, which way, how many drives and how hard:
no routes, no times of day, no trips. The id is random, not the comma's.

At the start of each drive potholed runs sync() in the background: upload ours, download everyone's into SHARE_DIR.
Other commas' spots warn like our own ("Pothole ahead."), even before we've hit them.

Set up (selfdrive/potholes/SHARING.md): an rclone remote named `potholes` with scope `drive` and root_folder_id set
to the shared pothole-map folder, so it can read everyone's files there and nothing else. The dashcam's `gdrive`
remote (scope drive.file) only sees files it made itself: without a `potholes` remote, gdrive:pothole-map is used,
which uploads ours but can't read anyone else's.

  python -m openpilot.selfdrive.potholes.share now   # sync now and say what's there
"""
import argparse
import json
import secrets
import subprocess
import time
from pathlib import Path

from openpilot.selfdrive.potholes import jolts

RCLONE_DIR = Path('/data/rclone')
RCLONE = RCLONE_DIR / 'rclone'
CONFIG = RCLONE_DIR / 'rclone.conf'
SHARE_REMOTE = 'potholes'  # scope drive, root_folder_id = the shared folder: everyone's files, nothing else
FALLBACK = 'gdrive:pothole-map'  # the dashcam's remote (drive.file): uploads ours, sees only what it made
SHARE_DIR = Path('/data/media/0/potholes/shared')
ID_PATH = Path('/data/media/0/potholes/share_id')
SHARE_MIN_SPEED = 22.0  # m/s (~50 mph): only hits this fast are shared
SHARE_MAX_AGE_DAYS = 60
TIMEOUT_S = 60


def device_id(path: Path = ID_PATH) -> str:
  """A random id for our file, made once (nothing to do with the comma's own ids)."""
  try:
    return path.read_text().strip()
  except OSError:
    path.parent.mkdir(parents=True, exist_ok=True)
    sid = secrets.token_hex(4)
    path.write_text(sid + '\n')
    return sid


def freeway_spots(all_jolts: list[dict], now: float | None = None) -> list[dict]:
  """Our spots to share: from hits at SHARE_MIN_SPEED+, felt on 2+ drives, the last within SHARE_MAX_AGE_DAYS."""
  now = time.time() if now is None else now  # noqa: TID251  (dates, for fading out old spots)
  fast = [j for j in all_jolts if j.get('v', 0.0) >= SHARE_MIN_SPEED]
  out = []
  for s in jolts.spots(fast):
    if len(s.drives) < jolts.WARN_MIN_DRIVES or now - s.last > SHARE_MAX_AGE_DAYS * 86400:
      continue
    out.append({'lat': round(s.lat, 5), 'lon': round(s.lon, 5),
                'bearing': None if s.bearing is None else round(s.bearing), 'drives': len(s.drives),
                'worst': round(s.worst, 1), 'day': time.strftime('%Y-%m-%d', time.localtime(s.last))})
  return out


def write_own(spots: list[dict], path: Path) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(json.dumps({'version': 1, 'spots': spots}, separators=(',', ':')))


def load_shared(share_dir: Path = SHARE_DIR, own_id: str | None = None) -> list[jolts.Spot]:
  """Every other comma's spots, as jolts.Spot (with their drive count), ready for jolts.Warner."""
  out = []
  for f in sorted(share_dir.glob('spots_*.json')):
    if own_id is not None and f.name == f'spots_{own_id}.json':
      continue  # ours: our own map already has it
    try:
      for d in json.loads(f.read_text()).get('spots', []):
        s = jolts.Spot(float(d['lat']), float(d['lon']), d.get('bearing'))
        s.drives = {f"{f.stem}:{i}" for i in range(int(d.get('drives', 0)))}
        s.hits, s.worst = len(s.drives), float(d.get('worst', 0.0))
        out.append(s)
    except (OSError, ValueError, KeyError, TypeError):
      continue  # a broken or half-synced file: skip it
  return out


def share_path(config: Path = CONFIG) -> str | None:
  """Where the shared files are: the `potholes` remote's root, else the dashcam remote's pothole-map folder, else None
  (rclone not set up)."""
  try:
    text = config.read_text()
  except OSError:
    return None
  if f'[{SHARE_REMOTE}]' in text:
    return f'{SHARE_REMOTE}:'
  if f"[{FALLBACK.split(':', 1)[0]}]" in text:
    return FALLBACK
  return None


def configured(rclone: Path = RCLONE, config: Path = CONFIG) -> bool:
  return rclone.is_file() and share_path(config) is not None


def _opts(config: Path) -> list[str]:
  return ['--config', str(config), '--retries', '2', '--low-level-retries', '5', '--stats', '0',
          '--log-level', 'ERROR', '--contimeout', '15s', '--timeout', '30s']


def sync_commands(own: Path, sid: str, share_dir: Path = SHARE_DIR, rclone: Path = RCLONE, config: Path = CONFIG,
                  where: str | None = None) -> list[list[str]]:
  """Upload ours (replacing the last one), then download everyone's."""
  where = where or share_path(config) or FALLBACK
  sep = '' if where.endswith(':') else '/'
  return [[str(rclone), 'copyto', str(own), f'{where}{sep}spots_{sid}.json'] + _opts(config),
          [str(rclone), 'copy', where, str(share_dir), '--include', 'spots_*.json'] + _opts(config)]


def sync(run=None, jolts_path: Path = jolts.JOLTS_PATH, share_dir: Path = SHARE_DIR, id_path: Path = ID_PATH,
         **rclone_kw) -> tuple[bool, int]:
  """Write our freeway spots, upload them, download everyone's. Returns (all went fine, spots shared by us).
  `run(cmd)` returns rclone's exit code (tests swap it)."""
  def default_run(cmd):
    try:
      return subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=TIMEOUT_S).returncode
    except (OSError, subprocess.TimeoutExpired):
      return -1
  run = run or default_run
  sid = device_id(id_path)
  mine = freeway_spots(jolts.read_jolts(jolts_path))
  own = share_dir.parent / 'my_shared_spots.json'
  write_own(mine, own)
  share_dir.mkdir(parents=True, exist_ok=True)
  ok = all(run(cmd) == 0 for cmd in sync_commands(own, sid, share_dir, **rclone_kw))
  return ok, len(mine)


def main(argv: list[str] | None = None) -> None:
  ap = argparse.ArgumentParser(description="Share freeway potholes through the shared Google Drive folder.")
  ap.add_argument('cmd', choices=['now', 'status'])
  args = ap.parse_args(argv)
  if args.cmd == 'now':
    if not configured():
      print(f"not set up: needs {RCLONE} and {CONFIG} with a [{SHARE_REMOTE}] remote (see SHARING.md)")
      return
    if share_path() == FALLBACK:
      print(f"no [{SHARE_REMOTE}] remote: uploading ours with {FALLBACK}, but it can't read other commas' files")
    ok, n = sync()
    print(f"{'synced' if ok else 'sync failed (no internet, or no pothole-map folder in your Drive?)'}: " +
          f"we share {n} freeway spot(s)")
  sid = device_id()
  others = load_shared(own_id=sid)
  cars = {f.stem for f in SHARE_DIR.glob('spots_*.json')} - {f'spots_{sid}'}
  print(f"this comma: spots_{sid}.json | {len(others)} spot(s) from {len(cars)} other comma(s)")


if __name__ == '__main__':
  main()
