"""Share freeway potholes with other commas through a shared Google Drive folder.

Each comma keeps one small file in the shared folder, <REMOTE>:pothole-map/spots_<id>.json: its confirmed rough
spots on freeways only. A spot goes in when it was felt on 2+ drives, with hits at SHARE_MIN_SPEED (50 mph) or more
(that's freeways and expressways: neighborhood streets, parking lots and the roads around home never go in) and the
last hit within SHARE_MAX_AGE_DAYS (fixed potholes fade out). Only where, which way, how many drives and how hard:
no routes, no times of day, no trips. The id is random, not the comma's.

At the start of each drive potholed runs sync() in the background: upload ours, download everyone's into SHARE_DIR.
Other commas' spots warn like our own ("Pothole ahead."), even before we've hit them.

Set up: rclone as for the dashcam upload (selfdrive/blindspot/README.md, "Upload to Google Drive"). The folder's owner
makes a folder named pothole-map in their Google Drive and shares it (Editor) with each person's Google account; each
person opens "Shared with me", right-clicks it, Organize > Add shortcut > My Drive, so rclone finds it as
<REMOTE>:pothole-map. Then turn on the SharePotholes setting.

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
REMOTE = 'gdrive'  # the dashcam upload's remote
FOLDER = 'pothole-map'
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


def configured(rclone: Path = RCLONE, config: Path = CONFIG, remote: str = REMOTE) -> bool:
  try:
    return rclone.is_file() and f'[{remote}]' in config.read_text()
  except OSError:
    return False


def _opts(config: Path) -> list[str]:
  return ['--config', str(config), '--retries', '2', '--low-level-retries', '5', '--stats', '0',
          '--log-level', 'ERROR', '--contimeout', '15s', '--timeout', '30s']


def sync_commands(own: Path, sid: str, share_dir: Path = SHARE_DIR, rclone: Path = RCLONE, config: Path = CONFIG,
                  remote: str = REMOTE, folder: str = FOLDER) -> list[list[str]]:
  """Upload ours (replacing the last one), then download everyone's."""
  return [[str(rclone), 'copyto', str(own), f'{remote}:{folder}/spots_{sid}.json'] + _opts(config),
          [str(rclone), 'copy', f'{remote}:{folder}', str(share_dir), '--include', 'spots_*.json'] + _opts(config)]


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
      print(f"not set up: needs {RCLONE} and {CONFIG} with a [{REMOTE}] remote (the dashcam upload's)")
      return
    ok, n = sync()
    print(f"{'synced' if ok else 'sync failed (no internet, or no pothole-map folder in your Drive?)'}: " +
          f"we share {n} freeway spot(s)")
  sid = device_id()
  others = load_shared(own_id=sid)
  cars = {f.stem for f in SHARE_DIR.glob('spots_*.json')} - {f'spots_{sid}'}
  print(f"this comma: spots_{sid}.json | {len(others)} spot(s) from {len(cars)} other comma(s)")


if __name__ == '__main__':
  main()
