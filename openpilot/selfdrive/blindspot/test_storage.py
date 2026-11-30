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


def test_trim_internal_keeps_current(tmp_path):
  for i in range(4):
    _rec(tmp_path, f"rec_2026113{i}_120000", 1000)
  current = tmp_path / "rec_20261133_120000"
  removed = storage.trim(tmp_path, on_card=False, keep=current, cap=2500)
  assert [p.name for p in removed] == ["rec_20261130_120000", "rec_20261131_120000"]
  assert current.exists()


def test_trim_card_uses_fill(tmp_path, monkeypatch):
  for i in range(4):
    _rec(tmp_path, f"rec_2026113{i}_120000", 1000)
  used = [96]  # percent of the card; each recording deleted frees 4%
  real_rmtree = storage.shutil.rmtree

  def fake_rmtree(p, **kw):
    used[0] -= 4
    real_rmtree(p, **kw)

  monkeypatch.setattr(storage.shutil, "disk_usage", lambda _: storage.shutil._ntuple_diskusage(100, used[0], 100 - used[0]))
  monkeypatch.setattr(storage.shutil, "rmtree", fake_rmtree)
  current = tmp_path / "rec_20261131_120000"  # in progress: skipped even though it's old
  removed = storage.trim(tmp_path, on_card=True, keep=current, fill=0.90)
  assert [p.name for p in removed] == ["rec_20261130_120000", "rec_20261132_120000"]
  assert current.exists() and used[0] == 88
