import os

from openpilot.selfdrive.blindspot import storage


def _disk(sys_block, name, size, usb=True, parts=()):
  dev = sys_block.parent / "devices" / ("usb3/3-1/3-1.4/host0" if usb else "platform/ufs") / name
  dev.mkdir(parents=True)
  d = sys_block / name
  d.mkdir(parents=True)
  (d / "size").write_text(f"{size}\n")
  os.symlink(dev, d / "device")
  for p in parts:
    (d / p).mkdir()


def test_usb_disks_and_partition(tmp_path):
  sys_block = tmp_path / "block"
  _disk(sys_block, "sda", 500000, usb=False, parts=("sda1",))  # the comma's own UFS
  _disk(sys_block, "sdb", 62521344, parts=("sdb1",))  # a 32 GB card with one partition
  _disk(sys_block, "sdc", 0)  # an empty card reader
  _disk(sys_block, "sdd", 1000)  # a flash drive formatted without a partition table
  assert storage.usb_disks(sys_block) == ["sdb", "sdd"]
  assert storage.first_partition("sdb", sys_block) == "/dev/sdb1"
  assert storage.first_partition("sdd", sys_block) == "/dev/sdd"


def _rec(out_dir, name, size):
  d = out_dir / name
  d.mkdir()
  (d / "a.jpg").write_bytes(b"x" * size)
  return d


def test_is_full(tmp_path, monkeypatch):
  import shutil
  from collections import namedtuple
  from openpilot.selfdrive.blindspot import storage
  Usage = namedtuple('Usage', 'total used free')
  monkeypatch.setattr(shutil, 'disk_usage', lambda p: Usage(100, 95, 5))
  assert storage.is_full(tmp_path, True)  # card over 90% used
  assert not storage.is_full(tmp_path, False, min_free=4)
  assert storage.is_full(tmp_path, False, min_free=5)
