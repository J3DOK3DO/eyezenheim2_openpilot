"""Share potholes with other commas through a shared Google Drive folder.

Each comma keeps one small file in the shared folder, spots_<id>.json: its confirmed rough spots, on any road, but
never near where you park. A spot goes in when it was felt on 3+ drives (jolts.WARN_MIN_DRIVES), the last hit within SHARE_MAX_AGE_DAYS
(fixed potholes fade out), and it's at least PRIVATE_RADIUS from where any drive started or ended (home, work, a
friend's: jolts.ENDS_PATH, kept on the comma). Only jolts from drives whose start and end are both known count, so
drives from before this was added, or cut off by a power loss, never go in. Only where, which way, how many drives and
how hard: no routes, no times of day, no trips. The id is random, not the comma's.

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
PRIVATE_RADIUS = 800.0  # m (half a mile) around every place a drive started or ended: never shared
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


def private_places(ends: dict[str, dict[str, tuple[float, float]]]) -> list[tuple[float, float]]:
  return [p for e in ends.values() for p in e.values()]


def shareable_spots(all_jolts: list[dict], ends: dict[str, dict[str, tuple[float, float]]],
                    now: float | None = None, reports: list[dict] | None = None) -> list[dict]:
  """Our spots to share: from drives with a known start and end, felt on 3+ drives, the last within
  SHARE_MAX_AGE_DAYS, and PRIVATE_RADIUS or more from every place any drive started or ended. And your own reports,
  under the same rules (made in the last SHARE_MAX_AGE_DAYS, not near where you park), once at least one drive's start
  and end are known (before that, where you park isn't)."""
  now = time.time() if now is None else now  # noqa: TID251  (dates, for fading out old spots)
  closed = {d for d, e in ends.items() if 'start' in e and 'end' in e}
  cell = 0.02  # degrees (over 1.5 km here, more than PRIVATE_RADIUS): each place is filed in one, a check looks at 9
  grid: dict[tuple[int, int], list[tuple[float, float]]] = {}
  for p in private_places(ends):
    grid.setdefault((int(p[0] // cell), int(p[1] // cell)), []).append(p)

  def is_private(lat, lon):
    ci, cj = int(lat // cell), int(lon // cell)
    return any(jolts.distance_m(lat, lon, p[0], p[1]) < PRIVATE_RADIUS
               for di in (-1, 0, 1) for dj in (-1, 0, 1) for p in grid.get((ci + di, cj + dj), []))

  usable = [j for j in all_jolts if j.get('drive') in closed and not is_private(j['lat'], j['lon'])]
  out = []
  for s in jolts.spots(usable):
    if len(s.drives) < jolts.WARN_MIN_DRIVES or now - s.last > SHARE_MAX_AGE_DAYS * 86400 or is_private(s.lat, s.lon):
      continue
    out.append({'lat': round(s.lat, 5), 'lon': round(s.lon, 5),
                'bearing': None if s.bearing is None else round(s.bearing), 'drives': len(s.drives),
                'worst': round(s.worst, 1), 'day': time.strftime('%Y-%m-%d', time.localtime(s.last)), 'kind': s.kind})
  for d in (reports or []) if closed else []:
    t = float(d.get('t', now))
    if now - t > SHARE_MAX_AGE_DAYS * 86400 or is_private(float(d['lat']), float(d['lon'])):
      continue
    out.append({'lat': round(float(d['lat']), 5), 'lon': round(float(d['lon']), 5), 'bearing': d.get('bearing'),
                'drives': jolts.WARN_MIN_DRIVES, 'worst': 0.0, 'day': time.strftime('%Y-%m-%d', time.localtime(t)),
                'kind': 'bump' if d.get('kind') == 'bump' else 'pothole', 'reported': True})
  return out


def write_own(spots: list[dict], path: Path) -> None:
  path.parent.mkdir(parents=True, exist_ok=True)
  path.write_text(json.dumps({'version': 1, 'spots': spots}, separators=(',', ':')))


def load_shared(share_dir: Path = SHARE_DIR, own_id: str | None = None,
                cleared_path: Path = jolts.CLEARED_PATH) -> list[jolts.Spot]:
  """Every other comma's spots, as jolts.Spot (with their drive count), ready for jolts.Warner."""
  out = []
  for f in sorted(share_dir.glob('spots_*.json')):
    if own_id is not None and f.name == f'spots_{own_id}.json':
      continue  # ours: our own map already has it
    try:
      for d in json.loads(f.read_text()).get('spots', []):
        s = jolts.Spot(float(d['lat']), float(d['lon']), d.get('bearing'))
        n = int(d.get('drives', 0))
        if d.get('reported'):
          n = max(n, jolts.WARN_MIN_DRIVES)  # someone's own report: confirmed, whatever count their version used
        s.drives = {f"{f.stem}:{i}" for i in range(n)}
        s.hits, s.worst = len(s.drives), float(d.get('worst', 0.0))
        s.fixed_kind = 'bump' if d.get('kind') == 'bump' else 'pothole'
        s.source = 'shared'
        if jolts.is_cleared(s.lat, s.lon, s.bearing, cleared_path):
          continue  # we've driven over it smoothly enough times: fixed, as far as we're concerned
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
         ends_path: Path = jolts.ENDS_PATH, reports_path: Path = jolts.REPORTED_PATH, **rclone_kw) -> tuple[bool, int]:
  """Write our shareable spots, upload them, download everyone's. Returns (all went fine, spots shared by us).
  `run(cmd)` returns rclone's exit code (tests swap it)."""
  def default_run(cmd):
    try:
      return subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, timeout=TIMEOUT_S).returncode
    except (OSError, subprocess.TimeoutExpired):
      return -1
  run = run or default_run
  sid = device_id(id_path)
  mine = shareable_spots(jolts.read_jolts(jolts_path), jolts.read_ends(ends_path), reports=jolts.read_reports(reports_path))
  own = share_dir.parent / 'my_shared_spots.json'
  write_own(mine, own)
  share_dir.mkdir(parents=True, exist_ok=True)
  ok = all(run(cmd) == 0 for cmd in sync_commands(own, sid, share_dir, **rclone_kw))
  return ok, len(mine)


def main(argv: list[str] | None = None) -> None:
  ap = argparse.ArgumentParser(description="Share potholes through the shared Google Drive folder.")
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
          f"we share {n} spot(s)")
  sid = device_id()
  others = load_shared(own_id=sid)
  cars = {f.stem for f in SHARE_DIR.glob('spots_*.json')} - {f'spots_{sid}'}
  print(f"this comma: spots_{sid}.json | {len(others)} spot(s) from {len(cars)} other comma(s)")


if __name__ == '__main__':
  main()
