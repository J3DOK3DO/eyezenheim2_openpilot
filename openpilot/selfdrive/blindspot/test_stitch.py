import io

from PIL import Image

from openpilot.selfdrive.blindspot import stitch
from openpilot.selfdrive.blindspot.avi import MjpegAviWriter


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
  assert sorted(p.name for p in rec.iterdir()) == ["drive_152948.avi"]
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
  assert sorted(p.name for p in old.iterdir()) == ["drive_100000.avi"]
  assert sorted(p.name for p in new.iterdir()) == ["0000_100000.avi"]  # still recording: left alone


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
