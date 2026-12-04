"""Upload finished recordings to Google Drive (or anything rclone can reach), from the comma, while parked on Wi-Fi.

Set up once (see README, "Upload to Google Drive"): put rclone at RCLONE and its config, with a remote named REMOTE,
at CONFIG. With both there, every drive's joined video is copied straight into <REMOTE>:<FOLDER>/, named for when the
drive started: 2026-12-02_09-30-06.avi (several cameras: each drive in its own folder, 2026-12-02_09-30-06/, holding
..._left.avi, ..._rear.avi, ..._right.avi; over an hour: ..._2.avi). Nothing
else is uploaded. `flatten` turns folders uploaded the old way (one per drive) into the same named videos.
To stop uploading, turn off the BlindspotUpload setting (developer settings or sunnylink), delete CONFIG, or put a
file named `off` next to it.

- runs in the joining process (stitch.py --upload), after the drive is joined and before the card is unmounted
- blindspotd asks for it only when parked on Wi-Fi that isn't metered (a phone hotspot is metered), and stops it when
  the car drives off, so it never shares the USB hub or a hotspot with driving
- each folder is marked .uploaded once rclone has copied all of it; a folder cut off midway is copied again next time
  (rclone skips the files already there)
- only folders with nothing left to join, and not being recorded into
- first, recordings that start within 10 minutes of the last one ending (a stop in Park, a reboot) are joined into one
  video (trips.py), so a trip with stops is one file
- the files stay where they are: the card still frees space by deleting the oldest drives when it's full
"""
import argparse
import fcntl
import json
import os
import re
import signal
import subprocess
import time
from pathlib import Path

from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.blindspot import stitch, storage, trips

RCLONE_DIR = Path('/data/rclone')
RCLONE = RCLONE_DIR / 'rclone'
CONFIG = RCLONE_DIR / 'rclone.conf'
REMOTE = 'gdrive'
FOLDER = 'comma-dashcam'
MARKER = '.uploaded'
STATUS_PATH = '/dev/shm/blindspot_upload.json'
LOCK_PATH = '/dev/shm/blindspot_upload.lock'
VIDEO = re.compile(r'^drive_\d{6}(_[a-z]+)?(_\d+)?\.avi$')  # joined videos: drive_<time>[_<camera>][_<part>].avi
SUBTITLES = re.compile(r'^drive_\d{6}\.(?:srt|ass|wav)$')  # date, time and speed (timestamps.py), the mic (audio.py)
_STARTED = re.compile(r'(\d{8})_(\d{6})$')  # rec_<count>--20261202_093006, or the older rec_20261202_093006


def enabled() -> bool:
  """The BlindspotUpload setting (on by default; it does nothing until rclone is set up)."""
  try:
    from openpilot.common.params import Params
    return Params().get_bool("BlindspotUpload")
  except Exception:
    return True


def configured(rclone: Path = RCLONE, config: Path = CONFIG, remote: str = REMOTE) -> bool:
  """rclone is there and its config has the remote: uploading is possible."""
  try:
    if not (os.access(rclone, os.X_OK) and config.is_file()) or (config.parent / 'off').exists():
      return False
    return f'[{remote}]' in config.read_text()
  except OSError:
    return False


def pending(out_dir: Path, active_s: float | None = None) -> list[Path]:
  """Recording folders to upload, oldest first: joined (no 1-minute files left), not marked, not being written."""
  out = []
  for d in storage.recording_dirs(out_dir):
    if (d / MARKER).exists() or stitch.segments(d):
      continue
    if active_s is not None and stitch.being_recorded(d, active_s):
      continue
    if not any(d.glob('drive_*.avi')):
      continue  # no joined video (empty, or JPEG frames for detector tests)
    out.append(d)
  return out


def write_status(state: str, done: int, total: int, current: str = '', error: str = '',
                 path: str = STATUS_PATH) -> None:
  data = {'state': state, 'time': time.monotonic(), 'done': done, 'total': total,
          'current': current, 'error': error}
  tmp = f"{path}.{os.getpid()}.tmp"
  try:
    with open(tmp, 'w') as f:
      json.dump(data, f)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
  except OSError:
    pass


def videos(rec_dir: Path) -> list[Path]:
  return sorted(p for p in rec_dir.iterdir() if VIDEO.match(p.name))


def subtitle_files(rec_dir: Path) -> list[Path]:
  return sorted(p for p in rec_dir.iterdir() if SUBTITLES.match(p.name))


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


def drive_folder(rec_name: str, names: list[str]) -> str | None:
  """With several cameras, a drive's videos go in their own folder, named like them without the camera
  (2026-12-02_09-30-06/), so one drive is one download; a single camera's video goes straight into FOLDER."""
  if not any((m := VIDEO.match(n)) and m.group(1) in ('_left', '_rear', '_right', '_front') for n in names):
    return None
  m = _STARTED.search(rec_name)
  if not m:
    return f"undated_{rec_name}"  # not rec_..., which `flatten` would take for an old-style folder
  return video_name(rec_name, 'drive_000000.avi').removesuffix('.avi')


def rclone_commands(rec_dir: Path, rclone: Path = RCLONE, config: Path = CONFIG, remote: str = REMOTE,
                    folder: str = FOLDER) -> list[list[str]]:
  """One `rclone copyto` per joined video under its date-and-time name: several cameras into the drive's own folder,
  one camera straight into FOLDER (copyto skips a file that's already there with the same size, so a folder cut off
  midway only sends what's missing)."""
  out = []
  vids = videos(rec_dir)
  sub = drive_folder(rec_dir.name, [v.name for v in vids])
  base = f'{remote}:{folder}/{sub}' if sub else f'{remote}:{folder}'
  for v in vids:
    name = video_name(rec_dir.name, v.name)
    out.append([str(rclone), 'copyto', str(v), f'{base}/{name}', '--drive-chunk-size', '32M']
               + _rclone_opts(config))
  for sub in subtitle_files(rec_dir):  # named like the video(s), so a player finds them: 2026-12-02_09-30-06.srt
    name = video_name(rec_dir.name, sub.stem + '.avi').removesuffix('.avi') + sub.suffix
    out.append([str(rclone), 'copyto', str(sub), f'{base}/{name}'] + _rclone_opts(config))
  return out




class Stopped(Exception):
  pass


stop_requested = False  # SIGTERM seen (the car drove off): upload_everywhere doesn't go on to the next place


def upload_all(out_dir: Path, active_s: float | None = None, run=None, status_path: str = STATUS_PATH,
               is_enabled=enabled, lock_path: str = LOCK_PATH, **rclone_kw) -> bool | None:
  """Upload every pending folder. True: all done, False: one failed (tried again next time), None: nothing to do.
  `run(cmd)` returns rclone's exit code (tests swap it). SIGTERM (the car drove off) stops it between or mid-file.
  Another upload already running: None, it does the work."""
  # one upload at a time: two copying the same folder can leave duplicate files on Google Drive (it allows two files
  # with the same name). The lock goes with the process, so a crash or power cut never leaves it stuck.
  try:
    lock = open(lock_path, 'w')
    fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
  except OSError:
    cloudlog.info("blindspot upload: another upload is running, leaving it to that one")
    return None
  try:
    return _upload_all(out_dir, active_s, run, status_path, is_enabled, rclone_kw)
  finally:
    lock.close()


def _upload_all(out_dir, active_s, run, status_path, is_enabled, rclone_kw) -> bool | None:
  if is_enabled():
    write_status('joining trips', 0, 0, path=status_path)
    trips.join_trips(out_dir, active_s=active_s)  # recordings minutes apart (stops in Park) -> one video
  dirs = pending(out_dir, active_s)
  if not dirs:
    return None
  proc: list[subprocess.Popen] = []

  def default_run(cmd: list[str]) -> int:
    p = subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE)
    proc[:] = [p]
    _, err = p.communicate()
    proc.clear()
    if p.returncode:
      cloudlog.warning(f"blindspot upload: rclone: {err.decode(errors='replace')[-500:]}")
    return p.returncode

  stopped = []

  def on_stop(signum, frame):
    global stop_requested
    stop_requested = True
    stopped.append(signum)
    for p in proc:
      p.terminate()
  old = signal.signal(signal.SIGTERM, on_stop)
  run = run or default_run
  ok = True
  try:
    for i, d in enumerate(dirs):
      if stopped or not is_enabled():  # the car drove off, or the setting was turned off
        raise Stopped
      write_status('uploading', i, len(dirs), d.name, path=status_path)
      code = 0
      for cmd in rclone_commands(d, **rclone_kw):
        code = run(cmd)
        if stopped:
          raise Stopped
        if code:
          break
      if code == 0:
        (d / MARKER).write_text(time.strftime('%Y-%m-%d %H:%M:%S\n'))
        cloudlog.info(f"blindspot upload: {d.name} uploaded")
      else:
        ok = False
        write_status('failed', i, len(dirs), d.name, f'rclone exit {code}', path=status_path)
        if code in (3, 4, 5, 7):  # bad config, quota, not reachable: the rest would fail too
          return False
    write_status('uploaded' if ok else 'failed', len(dirs), len(dirs), path=status_path)
    return ok
  except Stopped:
    write_status('stopped', 0, len(dirs), error='car drove off or upload turned off', path=status_path)
    cloudlog.info("blindspot upload: stopped; the rest goes next time")
    return False
  finally:
    signal.signal(signal.SIGTERM, old)


def places(out_dir: Path | None, card_mounted: bool | None = None) -> list[Path]:
  """Where recordings are: the folder given (where this drive was recorded) first, then the card if it's mounted, then
  the comma's own storage, each once. Drives recorded without the card stay on the comma and go up too."""
  mounted = storage.is_mounted() if card_mounted is None else card_mounted
  out = [out_dir] if out_dir is not None else []
  for d in ([storage.MOUNT_POINT / storage.CARD_SUBDIR] if mounted else []) + [storage.INTERNAL_DIR]:
    if d not in out and d.is_dir():
      out.append(d)
  return out


def upload_everywhere(dirs: list[Path], active_s: float | None = None, upload=None) -> bool | None:
  """upload_all() for each place in turn; stops after one where the car drove off or the setting was turned off."""
  global stop_requested
  stop_requested = False
  upload = upload or upload_all
  result = None
  for d in dirs:
    r = upload(d, active_s=active_s)
    if r is not None:
      result = r if result is None else (result and r)
    if stop_requested or not enabled():
      break
  return result


def flatten(run_out=None, rclone: Path = RCLONE, config: Path = CONFIG, remote: str = REMOTE,
            folder: str = FOLDER) -> tuple[int, int]:
  """Tidy what the old way uploaded: each <folder>/rec_*/ on Drive -> its videos moved up into <folder>/ under their
  date-and-time names, then the emptied folder (and its .json) deleted. Returns (videos moved, folders removed).
  `run_out(cmd)` returns (exit code, output); tests swap it."""
  def default(cmd):
    p = subprocess.run(cmd, stdin=subprocess.DEVNULL, capture_output=True, text=True)
    if p.returncode:
      print(p.stderr.strip()[-500:])
    return p.returncode, p.stdout
  run_out = run_out or default
  opts = _rclone_opts(config)
  base = f'{remote}:{folder}'
  code, out = run_out([str(rclone), 'lsf', base, '--dirs-only'] + opts)
  if code:
    raise OSError(f"couldn't list {base} (rclone exit {code})")
  moved = removed = 0
  for rec in sorted(n.rstrip('/') for n in out.splitlines() if n.startswith('rec_')):
    code, out = run_out([str(rclone), 'lsf', f'{base}/{rec}', '--files-only', '--format', 'pt', '--separator', '|']
                        + opts)
    if code:
      continue
    ok = True
    for line in out.splitlines():
      name, _, mod = line.partition('|')
      if not VIDEO.match(name):
        continue
      try:
        when = time.mktime(time.strptime(mod[:19], '%Y-%m-%d %H:%M:%S'))
      except ValueError:
        when = None
      new = video_name(rec, name, when)
      code, _ = run_out([str(rclone), 'moveto', f'{base}/{rec}/{name}', f'{base}/{new}'] + opts)
      if code:
        ok = False
      else:
        moved += 1
        print(f"{rec}/{name} -> {new}")
    if ok:  # every video is out: what's left is the .json
      code, _ = run_out([str(rclone), 'purge', f'{base}/{rec}'] + opts)
      removed += code == 0
  return moved, removed


def main():
  ap = argparse.ArgumentParser(description="Upload joined recordings now (by hand: it doesn't check for Wi-Fi).")
  ap.add_argument('out_dir', type=Path, nargs='?', help="only this folder (default: the card if mounted, and the comma's storage)")
  ap.add_argument('--list', action='store_true', help="only list what would be uploaded")
  ap.add_argument('--flatten', action='store_true',
                  help="once: turn the per-drive folders already on Drive into date-and-time named videos")
  args = ap.parse_args()
  dirs = [args.out_dir] if args.out_dir else places(None)
  if not enabled():
    print("upload is turned off (BlindspotUpload setting)")
    return
  if not configured():
    print(f"not set up: needs {RCLONE} and {CONFIG} with a [{REMOTE}] remote (see the blindspot README)")
    return
  if args.flatten:
    moved, removed = flatten()
    print(f"{moved} video(s) moved into {FOLDER}/, {removed} folder(s) removed")
    return
  for d in dirs:
    for trip in trips.plan(d, active_s=10.0):
      print(f"joins into one video: {', '.join(r.name for r in trip)}")
    recs = pending(d, active_s=10.0)
    print(f"{len(recs)} recording(s) to upload from {d}: {', '.join(r.name for r in recs) or '-'}")
  if not args.list:
    print({True: "all uploaded", False: "some failed, see /dev/shm/blindspot_upload.json",
           None: "nothing to do, or another upload is already running (cat /dev/shm/blindspot_upload.json)"}[
      upload_everywhere(dirs, active_s=10.0)])


if __name__ == '__main__':
  main()
