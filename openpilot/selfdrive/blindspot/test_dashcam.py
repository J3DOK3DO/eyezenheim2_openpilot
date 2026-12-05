import json
import time
import types

import pytest

from openpilot.selfdrive.blindspot import dashcam, smalld
from openpilot.selfdrive.blindspot.test_small import _seg

T0 = time.mktime((2026, 12, 4, 8, 39, 39, 0, 0, -1))  # a made-up drive start, local time


@pytest.fixture(autouse=True)
def _same_boot(monkeypatch, tmp_path):
  monkeypatch.setattr(dashcam, 'boot_id', lambda: 'abcd1234')
  monkeypatch.setattr(dashcam, 'LOCK_PATH', str(tmp_path / 'lock'))


def _record(root, role, minutes, start_mono=1000.0, stale_wall=1791790000.0, real=True):
  """A drive's working files, as the recorder leaves them (2 s each here, standing in for a minute)."""
  out = []
  for i in range(minutes):
    p = dashcam.work_path(root, role, start_mono + 60 * i, stale_wall + 60 * i)
    if real:
      _seg(p)
    else:
      p.write_bytes(b'x')
    out.append(p)
  return out


def test_minutes_are_named_for_when_they_really_started_once_the_time_is_known(tmp_path):
  _record(tmp_path, 'left', 2)
  offset = T0 - 1000.0  # the real time came (GPS or internet): wall = monotonic + offset
  later = time.time() + 100  # noqa: TID251  (file times are wall clock)
  assert dashcam.convert(tmp_path, None, now=later) == []  # time not known yet: they wait
  made = dashcam.convert(tmp_path, offset, now=later)
  assert [p.name for p in made] == ['2026-12-04_08-39-39_left.mp4', '2026-12-04_08-40-39_left.mp4']
  assert sorted(p.name for p in (tmp_path / 'HD' / 'Left').iterdir()) == ['2026-12-04_08-39-39_left.mp4',
                                                                          '2026-12-04_08-40-39_left.mp4']
  assert (tmp_path / 'LowRes' / 'Left' / '2026-12-04_08-39-39_left.mp4').exists()


def test_hd_is_the_cameras_own_jpegs_in_an_mp4(tmp_path):
  import av
  src = _seg(tmp_path / 'a.avi')
  dashcam.hd_mp4(src, tmp_path / 'a.mp4')
  with av.open(str(tmp_path / 'a.mp4')) as c:
    s = c.streams.video[0]
    assert s.codec_context.name == 'mjpeg' and len(list(c.decode(s))) == 60


def test_the_minute_being_recorded_waits(tmp_path):
  works = _record(tmp_path, 'front', 2, real=False)
  enc = []
  now = time.time() + 1  # noqa: TID251  (file times are wall clock)
  made = dashcam.convert(tmp_path, T0 - 1000.0, now=now, encode=lambda s, o, **k: enc.append(o) or False)
  assert made == [] and enc == []  # written a moment ago: still being recorded
  assert all(w.exists() for w in works)


def test_from_before_a_reboot_or_at_the_end_without_the_time_the_clock_as_it_was(tmp_path):
  p = tmp_path / 'HD' / 'Front' / f".rec_front_ffff0000_5000_{int(T0)}.avi"
  p.parent.mkdir(parents=True)
  assert dashcam.minute_start(p, None, False) == T0  # another boot: its own clock
  q = p.with_name(f".rec_front_abcd1234_5000_{int(T0)}.avi")
  assert dashcam.minute_start(q, None, False) is None and dashcam.minute_start(q, None, True) == T0


def test_five_minutes_make_an_upload_video_and_a_gap_or_the_end_closes_one_early(tmp_path):
  names = [f"{dashcam.stamp(T0 + 60 * i)}_front.mp4" for i in range(7)]
  names += [f"{dashcam.stamp(T0 + 3600)}_front.mp4"]  # an hour later
  assert [len(g) for g in dashcam.groups(names, recording=True, now=T0 + 3700)] == [5, 2]  # the last one waits
  assert [len(g) for g in dashcam.groups(names, recording=False, now=T0 + 3700)] == [5, 2, 1]
  # still recording, the newest minute long ago (the LowRes lagging behind): it still waits for its five
  late = [f"{dashcam.stamp(T0 + 60 * i)}_front.mp4" for i in range(6)]
  assert [len(g) for g in dashcam.groups(late, recording=True, now=T0 + 7200)] == [5]


def test_upload_videos_join_lowres_minutes_and_go_up_once(tmp_path):
  import av
  _record(tmp_path, 'right', 6)
  dashcam.convert(tmp_path, T0 - 1000.0, final=True)
  made = dashcam.join_ready(tmp_path, final=True)
  assert [p.name for p in made] == ['2026-12-04_08-39-39_right_5minute.mp4', '2026-12-04_08-44-39_right_5minute.mp4']
  with av.open(str(made[0])) as c:
    assert len(list(c.decode(c.streams.video[0]))) == 5 * 30  # five minutes (2 s each here) at 15 fps
  assert dashcam.join_ready(tmp_path, final=True) == []  # each minute joined once
  sent = []
  assert dashcam.upload_waiting(tmp_path, run=lambda cmd: sent.append(cmd[3]) or 0) == 2
  assert sent[0] == 'gdrive:Comma-Dashcam/Right/2026-12-04_08-39-39_right_5minute.mp4'
  assert dashcam.upload_waiting(tmp_path, run=lambda cmd: 0) is None  # all up
  assert sorted(p.name for p in (tmp_path / 'Upload' / 'Right').glob('*.mp4')) == [p.name for p in made]


def test_no_internet_nothing_marked(tmp_path):
  d = tmp_path / 'Upload' / 'Front'
  d.mkdir(parents=True)
  (d / '2026-12-04_08-39-39_front_5minute.mp4').write_bytes(b'v')
  assert dashcam.upload_waiting(tmp_path, run=lambda cmd: 1) == 0
  assert len(dashcam.waiting_uploads(tmp_path)) == 1


def test_trim_deletes_the_oldest_minutes_first(tmp_path):
  for top, cam in (('HD', 'Front'), ('LowRes', 'Front'), ('Upload', 'Front')):
    (tmp_path / top / cam).mkdir(parents=True)
  for i in range(3):
    s = dashcam.stamp(T0 + 60 * i)
    (tmp_path / 'HD' / 'Front' / f"{s}_front.mp4").write_bytes(b'x')
    (tmp_path / 'LowRes' / 'Front' / f"{s}_front.mp4").write_bytes(b'x')
  (tmp_path / 'HD' / 'Front' / '.rec_front_abcd1234_1_1.avi').write_bytes(b'x')  # being recorded: never
  left = [4]
  gone = dashcam.trim(tmp_path, True, is_full=lambda: left.__setitem__(0, left[0] - 1) or left[0] >= 0)
  assert [p.parent.parent.name + '/' + p.name for p in gone] == [
    f"HD/{dashcam.stamp(T0)}_front.mp4", f"LowRes/{dashcam.stamp(T0)}_front.mp4",
    f"HD/{dashcam.stamp(T0 + 60)}_front.mp4", f"LowRes/{dashcam.stamp(T0 + 60)}_front.mp4"]


def test_the_old_layout_is_removed(tmp_path, monkeypatch):
  old = tmp_path / 'blindspot'
  (old / 'rec_00000001--20261204_074032').mkdir(parents=True)
  monkeypatch.setattr(dashcam, 'OLD_DIRS', (old,))
  monkeypatch.setattr(dashcam.storage, 'MOUNT_POINT', tmp_path / 'card')
  assert dashcam.remove_old_layout(card_mounted=False) == [old] and not old.exists()


def test_clock_from_smalld_for_this_boot_only(tmp_path):
  p = str(tmp_path / 'clock.json')
  flag = tmp_path / 'synced'
  assert dashcam.clock_offset(p, flag) is None
  dashcam.write_clock(123.0, p)
  assert dashcam.clock_offset(p, flag) == 123.0
  with open(p, 'w') as f:
    json.dump({'boot': 'ffff0000', 'offset': 5.0}, f)
  assert dashcam.clock_offset(p, flag) is None  # from before a reboot
  flag.touch()
  assert dashcam.clock_offset(p, flag) is not None  # systemd synchronized the clock


class _SM(dict):
  def __init__(self, temp=50.0):
    super().__init__(deviceState=types.SimpleNamespace(maxTempC=temp))
    self.seen = {'deviceState': True}


def test_smalld_does_each_place_and_one_failing_doesnt_stop_the_other(tmp_path, monkeypatch):
  monkeypatch.setattr(smalld.small, 'enabled', lambda: True)
  monkeypatch.setattr(smalld, 'online', lambda sm: True)
  monkeypatch.setattr(smalld.upload, 'configured', lambda: True)
  monkeypatch.setattr(dashcam, 'trim', lambda root, on_card: [])
  card, internal = tmp_path / 'card', tmp_path / 'internal'
  card.mkdir()
  internal.mkdir()
  monkeypatch.setattr(dashcam, 'INTERNAL_ROOT', internal)
  calls = []

  def process(root, offset, final, online, hot, configured):
    calls.append((root.name, online, hot))
    if root == card:
      raise OSError("the card dropped out")
    return 2, 1
  assert smalld.run_once(_SM(85.0), [card, internal], offset=0.0, process=process) == (2, 1)
  assert calls == [('card', True, True), ('internal', True, True)]


def _frames(path):
  import av
  with av.open(str(path)) as c:
    assert c.format.name.startswith('mov')
    st = c.streams.video[0]
    pts = [p.pts for p in c.demux(st) if p.pts is not None]
    assert min(pts) * st.time_base < 0.2 and len(set(pts)) == len(pts)  # starts at the start, no overlapping minutes
    return len(pts)


def _qseg(realdata, route, n, mtime, data=None):
  d = realdata / f"{route}--{n}"
  d.mkdir(parents=True, exist_ok=True)
  q = d / 'qcamera.ts'
  if data is None:
    from openpilot.selfdrive.blindspot.test_qcam_overlay import _qcam
    _qcam(q, frames=10, w=64, h=48)  # a real MPEG-TS video, like openpilot's
  else:
    q.write_bytes(data)
  import os
  os.utime(q, (mtime, mtime))
  return q


def test_qcamera_five_minutes_joined_uploaded_and_kept(tmp_path):
  realdata, root = tmp_path / 'realdata', tmp_path / 'card'
  (root / 'qcamera').mkdir(parents=True)
  (root / 'qcamera' / '.since').write_text(f"{T0 - 10}\n")
  _qseg(realdata, '00000001--aaaa', 9, T0 - 3600)  # a drive from before it was turned on: not sent
  for n in range(7):
    _qseg(realdata, '0000008f--9a85', n, T0 + 60 * (n + 1))  # minute n written to its end
  now = T0 + 60 * 7 + 5  # minute 6 still being written
  made = dashcam.qcam_join(root, realdata, now=now, overlay=False)
  assert [p.name for p in made] == [f"{dashcam.stamp(T0)}_qcamera_5minute.mp4"]
  assert _frames(made[0]) == 50  # the five minutes one after another, in an .mp4 (Google Drive plays it)
  assert dashcam.qcam_join(root, realdata, now=now, overlay=False) == []  # each minute once; 5 waits for its group
  later = dashcam.qcam_join(root, realdata, now=now + 600, overlay=False)  # the drive ended: the shorter last one
  assert [_frames(p) for p in later] == [20]
  sent = []
  assert dashcam.upload_waiting(root, run=lambda cmd: sent.append(cmd[3]) or 0) == 2
  assert sent[0] == f"gdrive:Comma-Dashcam/qcamera/{dashcam.stamp(T0)}_qcamera_5minute.mp4"
  assert len(list((root / 'qcamera').glob('*.mp4'))) == 2  # kept on the card
  assert dashcam.upload_waiting(root, run=lambda cmd: 0) is None  # and each sent once
  assert (realdata / '0000008f--9a85--0' / 'qcamera.ts').exists()  # openpilot's own untouched


def test_qcamera_waits_for_the_real_time_after_a_reboot(tmp_path):
  realdata, root = tmp_path / 'realdata', tmp_path / 'card'
  for n in range(5):
    _qseg(realdata, '000000a2--aa6c', n, T0 + 60 * (n + 1))
  assert dashcam.qcam_join(root, realdata, now=T0 + 900, overlay=False, clock_known=False) == []
  assert not (root / 'qcamera' / '.since').exists()  # not marked with a stale clock


def test_old_data_folder_moved_over(tmp_path):
  old, new = tmp_path / 'blindspot', tmp_path / 'dashcam'
  (old / 'pylib' / 'av').mkdir(parents=True)
  (old / 'restart_pending').touch()
  (new / 'pylib').mkdir(parents=True)  # already made by a newer install: kept
  (new / 'pylib' / 'newer').touch()
  assert dashcam.storage.move_old_data(old, new)
  assert not old.exists()
  assert (new / 'restart_pending').exists()
  assert (new / 'pylib' / 'newer').exists() and not (new / 'pylib' / 'av').exists()
  assert not dashcam.storage.move_old_data(old, new)  # nothing left to move


def test_old_mount_folder_removed_only_when_empty(tmp_path, monkeypatch):
  monkeypatch.setattr(dashcam.storage, 'is_mounted', lambda p=None: False)
  empty, full = tmp_path / 'empty', tmp_path / 'full'
  empty.mkdir()
  (full / 'HD').mkdir(parents=True)
  dashcam.storage.drop_old_mount(empty)
  dashcam.storage.drop_old_mount(full)
  assert not empty.exists() and (full / 'HD').exists()


def test_old_qcamera_ts_made_into_mp4_and_sent_again(tmp_path):
  from openpilot.selfdrive.blindspot.test_qcam_overlay import _qcam
  root = tmp_path / 'card'
  (root / 'qcamera').mkdir(parents=True)
  old = _qcam(root / 'qcamera' / '2026-01-02_03-04-05_qcamera_5minute.ts', frames=10, w=64, h=48)
  (root / 'qcamera' / '.uploaded').write_text(old.name + '\n')  # the .ts went up already, but Drive can't play it
  made = dashcam.qcam_ts_to_mp4(root)
  assert [p.name for p in made] == ['2026-01-02_03-04-05_qcamera_5minute.mp4'] and _frames(made[0]) == 10
  assert not old.exists()
  assert dashcam.waiting_uploads(root) == made
