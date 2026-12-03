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


def test_names_count_up_whatever_the_clock_says(tmp_path):
  dec_1 = 1796137625.0  # 2026-12-01 07:07 PST
  first = storage.new_recording_name(tmp_path, True, dec_1)
  assert first.startswith("rec_00000001--20261201_")
  (tmp_path / first).mkdir()
  second = storage.new_recording_name(tmp_path, False)  # just rebooted, clock not set yet
  assert second == "rec_00000002--unsynced"
  (tmp_path / second).mkdir()
  oct_12 = 1791790592.0  # the clock months behind, but it still says it's valid
  third = storage.new_recording_name(tmp_path, True, oct_12)
  assert third.startswith("rec_00000003--20261012_")
  (tmp_path / third).mkdir()
  assert [p.name for p in storage.recording_dirs(tmp_path)] == [first, second, third]  # recorded order


def test_old_dated_folders_count_as_oldest(tmp_path):
  for n in ("rec_20261201_070705", "rec_20261012_003632", "rec_00000001--20261012_003700"):
    (tmp_path / n).mkdir()
  assert [p.name for p in storage.recording_dirs(tmp_path)] == [
    "rec_20261012_003632", "rec_20261201_070705", "rec_00000001--20261012_003700"]
  assert storage.new_recording_name(tmp_path, False) == "rec_00000002--unsynced"


def test_trim_deletes_by_count_not_by_date(tmp_path):
  older = tmp_path / "rec_00000009--20261201_070705"
  newer = tmp_path / "rec_0000000a--20261012_003632"  # recorded later, with the clock behind
  for d in (older, newer):
    d.mkdir()
    (d / "0000_000000.avi").write_bytes(b"x" * 1000)
  assert storage.trim(tmp_path, False, cap=1500) == [older]
  assert newer.exists()


def test_unsynced_folder_gets_its_time(tmp_path):
  d = tmp_path / "rec_00000002--unsynced"
  d.mkdir()
  f = open(d / "0000_000000.avi", "wb")  # still being written
  assert storage.is_unsynced(d)
  new = storage.dated_recording(d, 1796137625.0)
  assert new.name.startswith("rec_00000002--20261201_") and not storage.is_unsynced(new)
  f.write(b"more")  # the open file follows the rename
  f.close()
  assert (new / "0000_000000.avi").read_bytes() == b"more"
  assert storage.dated_recording(new, 1796137625.0) == new  # already dated: left as it is


def test_trim_internal_keeps_15_gb_free_not_a_2_gb_cap(tmp_path, monkeypatch):
  for i in range(4):
    _rec(tmp_path, f"rec_0000000{i + 1}--20261203_0{i}0000", 1000)
  free = [12]  # GB free on /data; each recording deleted frees 2
  real_rmtree = storage.shutil.rmtree

  def fake_rmtree(p, **kw):
    free[0] += 2
    real_rmtree(p, **kw)

  gb = 1024 ** 3
  monkeypatch.setattr(storage.shutil, "disk_usage", lambda _: storage.shutil._ntuple_diskusage(89 * gb, (89 - free[0]) * gb, free[0] * gb))
  monkeypatch.setattr(storage.shutil, "rmtree", fake_rmtree)
  current = tmp_path / "rec_00000004--20261203_030000"
  assert [p.name for p in storage.trim(tmp_path, on_card=False, keep=current)] == [
    "rec_00000001--20261203_000000", "rec_00000002--20261203_010000"]
  free[0] = 34  # plenty of room: a big earlier drive stays, however big
  assert storage.trim(tmp_path, on_card=False, keep=current) == []


def test_is_full(tmp_path, monkeypatch):
  import shutil
  from collections import namedtuple
  from openpilot.selfdrive.blindspot import storage
  Usage = namedtuple('Usage', 'total used free')
  monkeypatch.setattr(shutil, 'disk_usage', lambda p: Usage(100, 95, 5))
  assert storage.is_full(tmp_path, True)  # card over 90% used
  assert not storage.is_full(tmp_path, False, min_free=4)
  assert storage.is_full(tmp_path, False, min_free=5)
