"""Where blindspotd saves recordings: a USB card or flash drive on the hub if there is one, else the comma's /data.

AGNOS has USB mass storage, FAT32 (vfat) and ext4 in its kernel, but no exFAT, so cards must be FAT32 or ext4.
The first partition of the first removable USB disk is mounted at MOUNT_POINT (sudo -n, like the USB speaker fix).
On the card, recordings may use the card up to CARD_FILL; on /data they may fill it down to INTERNAL_MIN_FREE free.
Unmounted (after a sync) when blindspotd stops, i.e. when going offroad: pull the card only when parked.
"""
import os
import re
import shutil
import time
import subprocess
from pathlib import Path

INTERNAL_DIR = Path('/data/media/0/blindspot')
MOUNT_POINT = Path('/data/media/0/blindspot_card')
CARD_SUBDIR = 'blindspot'
# the comma's own storage: the dashcam may use it down to this much free space (the oldest drives go first). It was a
# 2 GB cap, which deleted a whole 45-minute three-camera drive (~15 GB) as soon as the next recording started.
# Above openpilot's own deleter (which frees its drive logs below ~10% / 5 GB), so the two don't fight.
INTERNAL_MIN_FREE = 15 * 1024 ** 3
CARD_FILL = 0.90  # keep 10% of the card free
SYS_BLOCK = Path('/sys/block')


def usb_disks(sys_block: Path = SYS_BLOCK) -> list[str]:
  """Block devices (sda, sdb, ...) that sit on USB, removable or not (many USB-C flash drives say not removable)."""
  out = []
  try:
    for d in sorted(sys_block.iterdir()):
      if not d.name.startswith('sd'):
        continue
      try:
        if '/usb' in os.path.realpath(d / 'device') and int((d / 'size').read_text()) > 0:
          out.append(d.name)
      except (OSError, ValueError):
        continue
  except OSError:
    pass
  return out


def first_partition(disk: str, sys_block: Path = SYS_BLOCK) -> str:
  """/dev/sda1 if the disk has partitions, else /dev/sda (a card formatted without a partition table)."""
  parts = sorted(p.name for p in (sys_block / disk).glob(f'{disk}[0-9]*'))
  return f"/dev/{parts[0] if parts else disk}"


def _run(cmd: list[str]) -> bool:
  try:
    return subprocess.run(cmd, check=False, timeout=15, capture_output=True).returncode == 0
  except (OSError, subprocess.TimeoutExpired):
    return False


def is_mounted(mount_point: Path = MOUNT_POINT) -> bool:
  try:
    return any(line.split()[1] == str(mount_point) for line in Path('/proc/mounts').read_text().splitlines())
  except (OSError, IndexError):
    return False


def mount_card(mount_point: Path = MOUNT_POINT) -> Path | None:
  """Mount the USB card if there is one and return its recordings folder, else None."""
  if not is_mounted(mount_point):
    disks = usb_disks()
    if not disks:
      return None
    dev = first_partition(disks[0])
    mount_point.mkdir(parents=True, exist_ok=True)
    uid, gid = os.getuid(), os.getgid()
    # FAT32 has no owners: mount it as this user. ext4 keeps owners: mount, then hand the folder over.
    ok = _run(['sudo', '-n', 'mount', '-t', 'vfat', '-o', f'uid={uid},gid={gid},umask=022,noatime,flush', dev, str(mount_point)])
    if not ok:
      ok = _run(['sudo', '-n', 'mount', '-t', 'ext4', '-o', 'noatime', dev, str(mount_point)])
      if ok:
        _run(['sudo', '-n', 'mkdir', '-p', str(mount_point / CARD_SUBDIR)])
        _run(['sudo', '-n', 'chown', f'{uid}:{gid}', str(mount_point / CARD_SUBDIR)])
    if not ok:
      return None
  out = mount_point / CARD_SUBDIR
  try:
    out.mkdir(exist_ok=True)
    probe = out / '.write_test'
    probe.write_bytes(b'ok')
    probe.unlink()
  except OSError:
    return None
  return out


def unmount_card(mount_point: Path = MOUNT_POINT) -> None:
  if is_mounted(mount_point):
    os.sync()
    _run(['sudo', '-n', 'umount', str(mount_point)])


# Folder names, like openpilot's routes (00000020--60f7bc6c69): a counter first, so the order never depends on the
# clock, which can be months off right after a reboot until GPS or the internet sets it (a December drive was named
# rec_20261012_003632, sorted before older drives, and was skipped by joining and first in line for deletion).
#   rec_00000021--20261201_070705   counter (8 hex digits) -- start time, from the clock
#   rec_00000022--unsynced          started before the clock was set; dated_recording() fills in the time later
# Older folders (rec_20261201_070705, before the counter) count as older than every counted one.
UNSYNCED = 'unsynced'
_COUNTED = re.compile(r'^rec_([0-9a-f]{8})--')


def _order(p: Path) -> tuple:
  m = _COUNTED.match(p.name)
  return (1, int(m.group(1), 16), p.name) if m else (0, 0, p.name)


def recording_dirs(out_dir: Path) -> list[Path]:
  """Oldest first: by counter (rec_<count>--...), the older uncounted rec_<date>_<time> folders before those."""
  return sorted((p for p in out_dir.glob('rec_*') if p.is_dir()), key=_order)


def new_recording_name(out_dir: Path, clock_ok: bool, wall: float | None = None) -> str:
  """rec_<count>--<start time>, the count one more than any folder here (nothing to keep in sync: the newest folder
  is never deleted first). Until the clock is right the time reads 'unsynced'."""
  counts = [int(m.group(1), 16) for p in out_dir.glob('rec_*') if (m := _COUNTED.match(p.name))]
  label = time.strftime('%Y%m%d_%H%M%S', time.localtime(wall)) if clock_ok else UNSYNCED
  return f"rec_{max(counts, default=0) + 1:08x}--{label}"


def is_unsynced(rec_dir: Path) -> bool:
  return rec_dir.name.endswith('--' + UNSYNCED)


def dated_recording(rec_dir: Path, started_wall: float) -> Path:
  """Fill in the start time of a rec_<count>--unsynced folder now that the clock is right. Files being written keep
  going (open files follow the rename). Returns the folder's path, renamed or not."""
  if not is_unsynced(rec_dir):
    return rec_dir
  new = rec_dir.with_name(rec_dir.name[:-len(UNSYNCED)] + time.strftime('%Y%m%d_%H%M%S', time.localtime(started_wall)))
  if new.exists():
    return rec_dir
  try:
    rec_dir.rename(new)
    return new
  except OSError:
    return rec_dir
  return rec_dir


def dir_size(p: Path) -> int:
  try:
    return sum(f.stat().st_size for f in p.iterdir() if f.is_file())
  except OSError:
    return 0


def is_full(out_dir: Path, on_card: bool, fill: float = CARD_FILL, min_free: int = INTERNAL_MIN_FREE) -> bool:
  """At the limit trim() keeps to: from here on, each new recording deletes the oldest ones."""
  try:
    du = shutil.disk_usage(out_dir)
  except OSError:
    return False
  return du.used >= fill * du.total if on_card else du.free <= min_free


def trim(out_dir: Path, on_card: bool, keep: Path | None = None, cap: int | None = None, fill: float = CARD_FILL,
         min_free: int = INTERNAL_MIN_FREE) -> list[Path]:
  """Delete the oldest recordings until the card is below `fill` (card), or /data has `min_free` bytes free
  (internal; `cap`: under that many bytes of recordings instead). Never deletes `keep`, the recording in progress."""
  removed = []
  recs = recording_dirs(out_dir)
  if not on_card and cap is None:
    for p in recs:
      try:
        if shutil.disk_usage(out_dir).free >= min_free:
          break
      except OSError:
        break
      if p != keep:
        shutil.rmtree(p, ignore_errors=True)
        removed.append(p)
  elif on_card:
    for p in recs:
      try:
        du = shutil.disk_usage(out_dir)
      except OSError:
        break
      if du.used <= fill * du.total:
        break
      if p != keep:
        shutil.rmtree(p, ignore_errors=True)
        removed.append(p)
  else:
    sizes = {p: dir_size(p) for p in recs}
    total = sum(sizes.values())
    for p in recs:
      if total <= cap:
        break
      if p != keep:
        shutil.rmtree(p, ignore_errors=True)
        total -= sizes[p]
        removed.append(p)
  return removed
