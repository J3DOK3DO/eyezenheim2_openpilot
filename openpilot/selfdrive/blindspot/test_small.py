import os
import types
from io import BytesIO

from PIL import Image

from openpilot.selfdrive.blindspot import small, smalld
from openpilot.selfdrive.blindspot.avi import MjpegAviWriter


def _jpeg(w, h, shade):
  b = BytesIO()
  Image.new('RGB', (w, h), (shade, 80, 160)).save(b, 'JPEG', quality=80)
  return b.getvalue()


def _seg(path, w=640, h=360, fps=30, seconds=2):
  v = MjpegAviWriter(path, w, h, fps)
  for i in range(int(fps * seconds)):
    v.write(_jpeg(w, h, (i * 4) % 255))
  v.close()
  return path


def _segs(rec, cam, n, start=100000):
  rec.mkdir(parents=True, exist_ok=True)
  for i in range(n):
    (rec / f"{cam}_{i:04d}_{start + i * 100:06d}.avi").write_bytes(b'x')


def test_a_piece_is_ready_once_its_five_minutes_are_written(tmp_path):
  rec = tmp_path / "rec_00000001--20261205_100000"
  _segs(rec, 'front', 7)
  assert [(c, k, len(s)) for c, k, s in small.pieces(rec, final=False)] == [('front', 0, 5)]  # 0005 started: 0-4 done
  assert [(c, k, len(s)) for c, k, s in small.pieces(rec, final=True)] == [('front', 0, 5), ('front', 1, 2)]
  _segs(rec, 'left', 5)
  assert [k for c, k, _ in small.pieces(rec, final=False) if c == 'left'] == []  # 0004 may still be being written


def test_encodes_a_small_h264_at_real_speed(tmp_path):
  import av
  segs = [_seg(tmp_path / f"front_000{i}_10000{i}.avi") for i in range(2)]
  out = tmp_path / 'front_000_100000.mp4'
  assert small.encode(segs, out)
  assert not (tmp_path / 'front_000_100000.mp4.part').exists()
  with av.open(str(out)) as c:
    s = c.streams.video[0]
    frames = list(c.decode(s))
    assert (s.codec_context.width, s.codec_context.height) == (480, 270) and s.codec_context.name == 'h264'
    assert len(frames) == 60  # 4 s at 15 fps
    assert abs(float((frames[-1].pts - frames[0].pts) * frames[-1].time_base) - 59 / 15) < 0.01  # real speed
  assert out.stat().st_size < 200_000
  assert small.out_size(640, 480) == (360, 270)


def test_make_skips_made_pieces_and_waits_while_hot(tmp_path, monkeypatch):
  monkeypatch.setattr(small, 'LOCK_PATH', str(tmp_path / 'lock'))
  rec = tmp_path / "rec_00000001--20261205_100000"
  _segs(rec, 'front', 6)
  made = []

  def enc(segs, out):
    made.append(out.name)
    out.write_bytes(b'v')
    return True
  assert small.make(rec, hot=True, encode_fn=enc) == [] and made == []
  assert [p.name for p in small.make(rec, encode_fn=enc)] == ['front_000_100000.mp4']
  assert small.make(rec, encode_fn=enc) == []  # already made
  assert [p.name for p in small.make(rec, final=True, hot=True, encode_fn=enc)] == ['front_001_100500.mp4']  # last one


def test_drive_names(tmp_path):
  assert small.remote_folder("rec_00000002--20261205_233000") == '2026-12-05_23-30-00'
  assert small.remote_name("rec_00000002--20261205_233000", 'front_001_233500.mp4') == '2026-12-05_23-35-00_front.mp4'
  assert small.remote_name("rec_00000002--20261205_233000", 'left_007_000500.mp4') == '2026-12-06_00-05-00_left.mp4'
  # the 1-minute files' own times from before the clock was set: ignored
  assert small.remote_name("rec_0000001e--20261204_083939", 'front_000_003632.mp4') == '2026-12-04_08-39-39_front.mp4'


def test_uploads_each_once_and_stops_when_offline(tmp_path):
  rec = tmp_path / "rec_00000003--20261205_100000"
  sub = rec / 'small'
  sub.mkdir(parents=True)
  for n in ('front_000_100000.mp4', 'front_001_100500.mp4', 'left_000_100000.mp4', 'front_002_101000.mp4.part'):
    (sub / n).write_bytes(b'v')
  (tmp_path / "rec_00000004--unsynced" / 'small').mkdir(parents=True)
  (tmp_path / "rec_00000004--unsynced" / 'small' / 'front_000_120000.mp4').write_bytes(b'v')
  sent = []
  assert small.upload_waiting(tmp_path, run=lambda cmd: sent.append(cmd[3]) or 0) == 3
  assert sent[0] == 'gdrive:comma-dashcam/2026-12-05_10-00-00/small/2026-12-05_10-00-00_front.mp4'
  assert small.upload_waiting(tmp_path, run=lambda cmd: 0) is None  # all up; the undated one waits for its date
  (sub / 'front_001_100500.mp4.up').unlink()
  (sub / 'left_000_100000.mp4.up').unlink()
  assert small.upload_waiting(tmp_path, run=lambda cmd: 1) == 0  # no internet: nothing marked
  assert len(small.waiting_uploads(tmp_path)) == 2


class _SM(dict):
  def __init__(self, net, temp=50.0):
    super().__init__(deviceState=types.SimpleNamespace(maxTempC=temp))
    self.seen, self.net = {'deviceState': True}, net


def test_smalld_uploads_on_any_internet_even_a_hotspot(tmp_path, monkeypatch):
  monkeypatch.setattr(small, 'enabled', lambda: True)
  monkeypatch.setattr(smalld, 'online', lambda sm: sm.net != 'none')  # deviceState.networkType
  monkeypatch.setattr(smalld.upload, 'configured', lambda: True)
  monkeypatch.setattr(smalld.stitch, 'stitch_running', lambda: False)
  calls = []
  monkeypatch.setattr(small, 'make', lambda rec, final, hot: calls.append((rec.name, final, hot)) or [])
  monkeypatch.setattr(small, 'upload_waiting', lambda d: 2)
  rec = tmp_path / "rec_00000005--20261205_100000"
  _segs(rec, 'front', 3)
  os.utime(rec / 'front_0002_100200.avi', None)  # being recorded
  assert smalld.run_once(_SM('wifi', 85.0), [tmp_path]) == (0, 2)
  assert calls == [(rec.name, False, True)]
  calls.clear()
  assert smalld.run_once(_SM('none'), [tmp_path]) == (0, None)  # offline: nothing made, nothing sent
  assert calls == []
  monkeypatch.setattr(smalld.stitch, 'stitch_running', lambda: True)
  calls.clear()
  smalld.run_once(_SM('wifi'), [tmp_path])
  assert calls == []  # joining runs: its folders are left alone


def test_parking_offline_makes_no_small_videos(tmp_path, monkeypatch):
  from openpilot.selfdrive.blindspot import stitch
  made = []
  monkeypatch.setattr(small, 'enabled', lambda: True)
  monkeypatch.setattr(small, 'have_encoder', lambda: True)
  monkeypatch.setattr(small, 'make', lambda rec, final: made.append(rec))
  monkeypatch.setattr(small, 'internet', lambda: False)
  stitch.make_last_small(tmp_path)
  assert made == []
  monkeypatch.setattr(small, 'internet', lambda: True)
  stitch.make_last_small(tmp_path)
  assert made == [tmp_path]


def test_setup_needed_says_what_is_missing(tmp_path, monkeypatch):
  import importlib.util
  monkeypatch.setattr(small.upload, 'configured', lambda: False)
  assert small.setup_needed(True) == "needs rclone"
  monkeypatch.setattr(small.upload, 'configured', lambda: True)
  monkeypatch.setattr(importlib.util, 'find_spec', lambda name: None)
  monkeypatch.setattr(small, 'PYLIB', tmp_path)
  assert small.setup_needed(True) == "needs encoder"
  (tmp_path / 'av').mkdir()
  assert small.setup_needed(False) == "needs camera on"
  assert small.setup_needed(True) == ""


def test_parking_online_uploads_the_last_small_videos_before_the_card_goes(tmp_path, monkeypatch):
  from openpilot.selfdrive.blindspot import stitch
  sent = []
  monkeypatch.setattr(small, 'enabled', lambda: True)
  monkeypatch.setattr(small.upload, 'configured', lambda: True)
  monkeypatch.setattr(small, 'upload_waiting', lambda d: sent.append(d) or 1)
  monkeypatch.setattr(small, 'internet', lambda: False)
  stitch.upload_waiting_small(tmp_path)
  assert sent == []
  monkeypatch.setattr(small, 'internet', lambda: True)
  stitch.upload_waiting_small(tmp_path)
  assert sent == [tmp_path]


def test_one_bad_folder_doesnt_stop_the_others_or_the_uploads(tmp_path, monkeypatch):
  monkeypatch.setattr(small, 'enabled', lambda: True)
  monkeypatch.setattr(smalld, 'online', lambda sm: True)
  monkeypatch.setattr(smalld.upload, 'configured', lambda: True)
  monkeypatch.setattr(smalld.stitch, 'stitch_running', lambda: False)
  for n in ('rec_00000001--20261205_100000', 'rec_00000002--20261205_110000'):
    _segs(tmp_path / n, 'front', 6)
  made = []

  def make(rec, final, hot):
    if rec.name.startswith('rec_00000001'):
      raise FileNotFoundError(rec)  # joined while we looked
    made.append(rec.name)
    return [rec]
  monkeypatch.setattr(small, 'make', make)
  monkeypatch.setattr(small, 'upload_waiting', lambda d: 1)
  assert smalld.run_once(_SM('wifi'), [tmp_path]) == (1, 1) and made == ['rec_00000002--20261205_110000']
