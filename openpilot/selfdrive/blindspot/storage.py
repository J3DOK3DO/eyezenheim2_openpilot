"""Where blindspotd saves recordings: a USB card or flash drive on the hub if there is one, else the comma's /data.

AGNOS has USB mass storage, FAT32 (vfat) and ext4 in its kernel, but no exFAT, so cards must be FAT32 or ext4.
The first partition of the first removable USB disk is mounted at MOUNT_POINT (sudo -n, like the USB speaker fix).
On the card, recordings may use the card up to CARD_FILL; on /data they're capped at INTERNAL_CAP bytes.
Unmounted (after a sync) when blindspotd stops, i.e. when going offroad: pull the card only when parked.
"""
import os
import shutil
import subprocess
from pathlib import Path

INTERNAL_DIR = Path('/data/media/0/blindspot')
MOUNT_POINT = Path('/data/media/0/blindspot_card')
CARD_SUBDIR = 'blindspot'
INTERNAL_CAP = 2 * 1024 ** 3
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


def recording_dirs(out_dir: Path) -> list[Path]:
  return sorted(p for p in out_dir.glob('rec_*') if p.is_dir())


def dir_size(p: Path) -> int:
  try:
    return sum(f.stat().st_size for f in p.iterdir() if f.is_file())
  except OSError:
    return 0


def trim(out_dir: Path, on_card: bool, keep: Path | None = None, cap: int = INTERNAL_CAP, fill: float = CARD_FILL) -> list[Path]:
  """Delete the oldest recordings until under the cap (internal) or the card is below `fill` (card).
  Never deletes `keep`, the recording in progress."""
  removed = []
  recs = recording_dirs(out_dir)
  if on_card:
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
