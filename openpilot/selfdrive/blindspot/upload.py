"""Upload finished recordings to Google Drive (or anything rclone can reach), from the comma, while parked on Wi-Fi.

Set up once (see README, "Upload to Google Drive"): put rclone at RCLONE and its config, with a remote named REMOTE,
at CONFIG. With both there, every drive's joined video (drive_*.avi, and drive_*.json for several cameras) is copied
to <REMOTE>:<FOLDER>/<rec folder>/ after the drive. Nothing else in the folder is uploaded.
To stop uploading, turn off the BlindspotUpload setting (developer settings or sunnylink), delete CONFIG, or put a
file named `off` next to it.

- runs in the joining process (stitch.py --upload), after the drive is joined and before the card is unmounted
- blindspotd asks for it only when parked on Wi-Fi that isn't metered (a phone hotspot is metered), and stops it when
  the car drives off, so it never shares the USB hub or a hotspot with driving
- each folder is marked .uploaded once rclone has copied all of it; a folder cut off midway is copied again next time
  (rclone skips the files already there)
- only folders with nothing left to join, and not being recorded into
- the files stay where they are: the card still frees space by deleting the oldest drives when it's full
"""
import argparse
import fcntl
import json
import os
import signal
import subprocess
import time
from pathlib import Path

from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.blindspot import stitch, storage

RCLONE_DIR = Path('/data/rclone')
RCLONE = RCLONE_DIR / 'rclone'
CONFIG = RCLONE_DIR / 'rclone.conf'
REMOTE = 'gdrive'
FOLDER = 'comma-dashcam'
MARKER = '.uploaded'
STATUS_PATH = '/dev/shm/blindspot_upload.json'
LOCK_PATH = '/dev/shm/blindspot_upload.lock'
UPLOAD = ('drive_*.avi', 'drive_*.json')  # the joined videos (and when each camera started); nothing else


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


def rclone_command(rec_dir: Path, rclone: Path = RCLONE, config: Path = CONFIG, remote: str = REMOTE,
                   folder: str = FOLDER) -> list[str]:
  cmd = [str(rclone), 'copy', str(rec_dir), f'{remote}:{folder}/{rec_dir.name}', '--config', str(config),
         '--transfers', '1', '--checkers', '2', '--drive-chunk-size', '32M', '--retries', '3',
         '--low-level-retries', '10', '--stats', '0', '--log-level', 'NOTICE']
  for pattern in UPLOAD:
    cmd += ['--include', pattern]
  return cmd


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
      code = run(rclone_command(d, **rclone_kw))
      if stopped:
        raise Stopped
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


def main():
  ap = argparse.ArgumentParser(description="Upload joined recordings now (by hand: it doesn't check for Wi-Fi).")
  ap.add_argument('out_dir', type=Path, nargs='?', help="only this folder (default: the card if mounted, and the comma's storage)")
  ap.add_argument('--list', action='store_true', help="only list what would be uploaded")
  args = ap.parse_args()
  dirs = [args.out_dir] if args.out_dir else places(None)
  if not enabled():
    print("upload is turned off (BlindspotUpload setting)")
    return
  if not configured():
    print(f"not set up: needs {RCLONE} and {CONFIG} with a [{REMOTE}] remote (see the blindspot README)")
    return
  for d in dirs:
    recs = pending(d, active_s=10.0)
    print(f"{len(recs)} recording(s) to upload from {d}: {', '.join(r.name for r in recs) or '-'}")
  if not args.list:
    print({True: "all uploaded", False: "some failed, see /dev/shm/blindspot_upload.json",
           None: "nothing to do, or another upload is already running (cat /dev/shm/blindspot_upload.json)"}[
      upload_everywhere(dirs, active_s=10.0)])


if __name__ == '__main__':
  main()
