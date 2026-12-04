import io

import pytest
from PIL import Image

from openpilot.selfdrive.blindspot import stitch
from openpilot.selfdrive.blindspot.avi import MjpegAviWriter


@pytest.fixture(autouse=True)
def _no_small_videos(monkeypatch):
  monkeypatch.setattr(stitch, 'make_last_small', lambda rec_dir: None)  # test_small.py
  monkeypatch.setattr(stitch, 'upload_waiting_small', lambda out_dir: None)

def _jpeg(i):
  buf = io.BytesIO()
  Image.new('RGB', (32, 24), (i * 7 % 256, 0, 0)).save(buf, 'JPEG')
  return buf.getvalue()


def _segment(path, frames, close=True):
  w = MjpegAviWriter(path, 32, 24, 10)
  for f in frames:
    w.write(f)
  if close:
    w.close()
  else:
    w.f.close()  # power cut: no index, header counts never patched


def _frames(path):
  return list(stitch.read_avi(path)[1])


def test_joins_into_one_file(tmp_path):
  rec = tmp_path / "rec_20261130_152948"
  rec.mkdir()
  all_frames = [_jpeg(i) for i in range(25)]
  _segment(rec / "0000_152948.avi", all_frames[:10])
  _segment(rec / "0001_153048.avi", all_frames[10:20])
  _segment(rec / "0002_153148.avi", all_frames[20:], close=False)  # the last minute was cut off
  out = stitch.stitch_dir(rec)
  assert [p.name for p in out] == ["drive_152948.avi"]
  assert sorted(p.name for p in rec.iterdir() if p.suffix not in ('.srt', '.ass') and not p.name.endswith('_overlay.avi')) == ["drive_152948.avi"]
  assert _frames(out[0]) == all_frames
  assert stitch.stitch_dir(rec) == []  # nothing left to do


def test_splits_long_drives(tmp_path):
  rec = tmp_path / "rec_20261130_100000"
  rec.mkdir()
  all_frames = [_jpeg(i) for i in range(12)]
  _segment(rec / "0000_100000.avi", all_frames[:6])
  _segment(rec / "0001_100100.avi", all_frames[6:])
  out = stitch.stitch_dir(rec, max_frames=5)
  assert [p.name for p in out] == ["drive_100000.avi", "drive_100000_2.avi", "drive_100000_3.avi"]
  assert sum((_frames(p) for p in out), []) == all_frames


def test_skips_drive_in_progress_and_redoes_half_done(tmp_path):
  old = tmp_path / "rec_20261130_100000"
  new = tmp_path / "rec_20261130_120000"
  for d in (old, new):
    d.mkdir()
    _segment(d / "0000_100000.avi", [_jpeg(1), _jpeg(2)])
  (old / "drive_100000.avi.partial").write_bytes(b"half")  # power lost mid-join last time
  stitch.stitch_all(tmp_path, before="rec_20261130_115959")
  assert sorted(p.name for p in old.iterdir() if p.suffix not in ('.srt', '.ass') and not p.name.endswith('_overlay.avi')) == ["drive_100000.avi"]
  assert sorted(p.name for p in new.iterdir() if p.suffix not in ('.srt', '.ass') and not p.name.endswith('_overlay.avi')) == ["0000_100000.avi"]  # still recording: left alone


def test_status_progress(tmp_path):
  import json
  out = tmp_path / "rec"
  out.mkdir()
  rec = out / "rec_20261130_100000"
  rec.mkdir()
  _segment(rec / "0000_100000.avi", [_jpeg(1)])
  _segment(rec / "0001_100100.avi", [_jpeg(2)])
  st = tmp_path / "status.json"
  assert stitch.stitch_all(out, card=True, status_path=str(st)) is True
  s = json.loads(st.read_text())
  assert (s['state'], s['done'], s['total'], s['card']) == ('saving', 2, 2, True)
  st.unlink()
  assert stitch.stitch_all(out, status_path=str(st)) is None  # nothing left: no status written
  assert not st.exists()


def test_clock_off_after_reboot_still_joins_the_drive(tmp_path):
  """The comma rebooted with its clock months behind: the new folder (rec_20261012_...) sorts before the drive
  (rec_20261201_...). Joining what blindspotd just finished must still pick up the December drive."""
  import os
  import time
  drive = tmp_path / "rec_20261201_070705"
  after_reboot = tmp_path / "rec_20261012_003632"
  for d in (drive, after_reboot):
    d.mkdir()
  _segment(drive / "0000_070705.avi", [_jpeg(1), _jpeg(2)])
  _segment(drive / "0001_070805.avi", [_jpeg(3)], close=False)  # power cut mid-file
  old = time.time() - 600
  for p in drive.iterdir():
    os.utime(p, (old, old))
  _segment(after_reboot / "0000_003632.avi", [_jpeg(4)])
  assert stitch.stitch_all(tmp_path, finished=[after_reboot.name], active_s=10) is True
  assert sorted(p.name for p in drive.iterdir() if p.suffix not in ('.srt', '.ass') and not p.name.endswith('_overlay.avi')) == ["drive_070705.avi"]
  assert sorted(p.name for p in after_reboot.iterdir() if p.suffix not in ('.srt', '.ass') and not p.name.endswith('_overlay.avi')) == ["drive_003632.avi"]
  assert len(_frames(drive / "drive_070705.avi")) == 3


def test_skips_only_the_folder_still_recording(tmp_path):
  import os
  import time
  done = tmp_path / "rec_20261201_090000"
  live = tmp_path / "rec_20261012_000000"  # sorts first, but it's the one being written
  for d in (done, live):
    d.mkdir()
    _segment(d / "0000_000000.avi", [_jpeg(1)])
  old = time.time() - 600
  os.utime(done / "0000_000000.avi", (old, old))
  assert stitch.stitch_all(tmp_path, active_s=10) is True
  assert [p.name for p in done.iterdir() if p.suffix not in ('.srt', '.ass') and not p.name.endswith('_overlay.avi')] == ["drive_000000.avi"]
  assert [p.name for p in live.iterdir()] == ["0000_000000.avi"]  # still recording: left alone
  assert stitch.being_recorded(live, 10) and not stitch.being_recorded(done, 10)


def test_joined_file_keeps_the_real_frame_rate(tmp_path):
  rec = tmp_path / "rec_00000001--20261201_111812"
  rec.mkdir()
  for name, fps, n in (("0000_111812.avi", 9.3, 6), ("0001_111912.avi", 9.5, 4)):
    w = MjpegAviWriter(rec / name, 32, 24, fps)
    for i in range(n):
      w.write(_jpeg(i))
    w.close()
  stitch.stitch_dir(rec)
  (_, _, fps), frames = stitch.read_avi(rec / "drive_111812.avi")
  assert len(list(frames)) == 10
  assert abs(fps - 10 / (6 / 9.3 + 4 / 9.5)) < 0.002  # frames over total seconds: ~9.38, not 10


def test_three_cameras_each_get_their_own_file(tmp_path):
  import json
  rec = tmp_path / "rec_00000031--20261205_152948"
  rec.mkdir()
  cams = {cam: [_jpeg(i + 40 * n) for i in range(12)] for n, cam in enumerate(("left", "rear", "right"))}
  for cam, frames in cams.items():
    first = "152949" if cam == "right" else "152948"  # one camera started a second later
    _segment(rec / f"{cam}_0000_{first}.avi", frames[:7])
    _segment(rec / f"{cam}_0001_153048.avi", frames[7:])
  (rec / "left_start.txt").write_text("1796212188.250\n")
  out = stitch.stitch_dir(rec)
  assert sorted(p.name for p in out) == ["drive_152948_left.avi", "drive_152948_rear.avi", "drive_152948_right.avi"]
  for cam, frames in cams.items():
    assert _frames(rec / f"drive_152948_{cam}.avi") == frames
  meta = json.loads((rec / "drive_152948.json").read_text())
  assert meta["left"]["start_wall"] == 1796212188.25 and meta["rear"]["start_wall"] is None
  assert meta["right"]["start_hms"] == "152949" and meta["rear"]["frames"] == 12
  assert sorted(p.name for p in rec.iterdir() if p.suffix not in ('.srt', '.ass') and not p.name.endswith('_overlay.avi')) == ["drive_152948.json", "drive_152948_left.avi",
                                                   "drive_152948_rear.avi", "drive_152948_right.avi"]


def test_more_than_ten_files_join_in_number_order(tmp_path):
  rec = tmp_path / "rec_00000032--20261205_100000"
  rec.mkdir()
  frames = [_jpeg(i) for i in range(12)]
  for i, f in enumerate(frames):
    _segment(rec / f"rear_{i:04d}_10{i:02d}00.avi", [f])
  stitch.stitch_dir(rec)
  assert _frames(rec / "drive_100000_rear.avi") == frames


def test_one_bad_camera_keeps_its_files_and_the_others_join(tmp_path, monkeypatch):
  import pytest
  rec = tmp_path / "rec_00000033--20261205_100000"
  rec.mkdir()
  _segment(rec / "left_0000_100000.avi", [_jpeg(1)])
  _segment(rec / "rear_0000_100000.avi", [_jpeg(2)])
  real = stitch._stitch_camera

  def flaky(rec_dir, cam, *a):
    if cam == "rear":
      raise OSError("disk full")
    return real(rec_dir, cam, *a)
  monkeypatch.setattr(stitch, "_stitch_camera", flaky)
  with pytest.raises(OSError, match="rear"):
    stitch.stitch_dir(rec)
  names = sorted(p.name for p in rec.iterdir() if p.suffix not in ('.srt', '.ass') and not p.name.endswith('_overlay.avi'))
  assert "drive_100000_left.avi" in names and "rear_0000_100000.avi" in names


def test_a_big_file_continues_in_the_next_before_1_gb(tmp_path, monkeypatch):
  rec = tmp_path / "rec_00000001--20261202_100000"
  rec.mkdir()
  frames = [_jpeg(i) for i in range(30)]
  _segment(rec / "0000_100000.avi", frames)
  monkeypatch.setattr(stitch, "MAX_BYTES", 10 * len(frames[0]) + 2000)  # ~10 frames a file (720p: ~45 min)
  out = stitch.stitch_dir(rec)
  assert len(out) >= 3 and out[1].name == "drive_100000_2.avi"
  assert sum((_frames(p) for p in out), []) == frames


def test_a_joined_drive_gets_date_time_and_speed_subtitles(tmp_path):
  from openpilot.selfdrive.blindspot import timestamps
  rec = tmp_path / "rec_00000040--20261205_152948"
  rec.mkdir()
  for name in ('left_0000_152948.avi', 'right_0000_152948.avi'):
    w = MjpegAviWriter(rec / name, 64, 48, 10)
    for _ in range(25):
      w.write(b'\xff\xd8jpeg\xff\xd9')
    w.close()
  (rec / 'left_start.txt').write_text('1000.0\n')
  (rec / 'right_start.txt').write_text('1000.4\n')
  timestamps.log_speed(rec, 1000.0, 10.0)
  (rec / 'audio_1000200.raw').write_bytes(b'\x01\x00' * 16000 * 3)  # the mic, from 0.2 s in
  stitch.stitch_dir(rec)
  import wave
  with wave.open(str(rec / 'drive_152948.wav')) as w:
    assert w.getnframes() == int(2.5 * 16000)  # as long as the videos
  srt = (rec / 'drive_152948.srt').read_text()
  assert srt.count(' --> ') == 3  # 2.5 s of video
  assert '<b>22 mph</b>' in srt
  assert (rec / 'drive_152948.ass').exists()


def test_a_front_camera_joins_like_the_others(tmp_path):
  rec = tmp_path / "rec_00000041--20261205_160000"
  rec.mkdir()
  for name in ('front_0000_160000.avi', 'left_0000_160000.avi'):
    w = MjpegAviWriter(rec / name, 64, 48, 10)
    for _ in range(5):
      w.write(b'\xff\xd8jpeg\xff\xd9')
    w.close()
  stitch.stitch_dir(rec)
  assert (rec / 'drive_160000_front.avi').exists() and (rec / 'drive_160000_left.avi').exists()
