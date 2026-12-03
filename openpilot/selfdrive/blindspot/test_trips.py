import io
import json
import os

from PIL import Image

from openpilot.selfdrive.blindspot import stitch, trips, upload
from openpilot.selfdrive.blindspot.avi import MjpegAviWriter

OLD = 1_700_000_000  # file times well in the past: nothing is being recorded


def _jpeg(i):
  buf = io.BytesIO()
  Image.new('RGB', (32, 24), (i * 7 % 256, 0, 0)).save(buf, 'JPEG')
  return buf.getvalue()


def _drive(root, name, frames, cams=(None,), size=(32, 24)):
  """A recording folder already joined: drive_<time>[_cam].avi (10 fps), and its .json with several cameras."""
  d = root / name
  d.mkdir()
  hms = name[-6:]
  meta = {}
  for cam in cams:
    p = d / f"drive_{hms}{'_' + cam if cam else ''}.avi"
    w = MjpegAviWriter(p, *size, 10)
    for f in frames:
      w.write(f)
    w.close()
    os.utime(p, (OLD, OLD))
    if cam:
      meta[cam] = {'files': [p.name], 'start_wall': 1000.0 + len(meta), 'fps': 10, 'frames': len(frames)}
  if meta:
    (d / f"drive_{hms}.json").write_text(json.dumps(meta))
  return d


def _frames(path):
  return list(stitch.read_avi(path)[1])


def test_recordings_minutes_apart_become_one_video(tmp_path):
  f = [_jpeg(i) for i in range(90)]
  a = _drive(tmp_path, "rec_00000005--20261201_084156", f[:30])   # 3 s, then parked 77 s
  _drive(tmp_path, "rec_00000006--20261201_084316", f[30:60])     # parked ~3 min
  _drive(tmp_path, "rec_00000007--20261201_084637", f[60:])
  later = _drive(tmp_path, "rec_00000008--20261201_103414", f[:10])  # almost 2 hours later: its own trip
  assert trips.plan(tmp_path) == [[a, tmp_path / "rec_00000006--20261201_084316", tmp_path / "rec_00000007--20261201_084637"]]
  assert trips.join_trips(tmp_path) == 2
  assert sorted(p.name for p in tmp_path.iterdir() if p.suffix not in ('.srt', '.ass') and not p.name.endswith('_overlay.avi')) == [a.name, later.name]
  assert sorted(p.name for p in a.iterdir() if p.suffix not in ('.srt', '.ass') and not p.name.endswith('_overlay.avi')) == ["drive_084156.avi"]
  assert _frames(a / "drive_084156.avi") == f
  assert trips.plan(tmp_path) == []  # 10:34 is still far from the joined trip's end


def test_gap_longer_than_ten_minutes_stays_apart(tmp_path):
  _drive(tmp_path, "rec_00000001--20261201_080000", [_jpeg(1)] * 10)
  _drive(tmp_path, "rec_00000002--20261201_081100", [_jpeg(2)] * 10)  # 11 min after
  assert trips.plan(tmp_path) == []


def test_uploaded_unsynced_or_different_cameras_are_left_alone(tmp_path):
  up = _drive(tmp_path, "rec_00000001--20261201_080000", [_jpeg(1)] * 10)
  (up / upload.MARKER).write_text("done")
  _drive(tmp_path, "rec_00000002--20261201_080100", [_jpeg(2)] * 10)  # the one before is already on Drive
  _drive(tmp_path, "rec_00000003--unsynced", [_jpeg(3)] * 10)
  _drive(tmp_path, "rec_00000004--20261201_090000", [_jpeg(4)] * 10)
  _drive(tmp_path, "rec_00000005--20261201_090100", [_jpeg(5)] * 10, size=(64, 48))  # another camera size
  _drive(tmp_path, "rec_00000006--20261201_090200", [_jpeg(6)] * 10, cams=('left', 'rear'))
  assert trips.plan(tmp_path) == []


def test_several_cameras_join_camera_by_camera(tmp_path):
  f = [_jpeg(i) for i in range(20)]
  a = _drive(tmp_path, "rec_00000001--20261202_080216", f[:10], cams=('left', 'rear'))
  _drive(tmp_path, "rec_00000002--20261202_080311", f[10:], cams=('left', 'rear'))
  assert trips.join_trips(tmp_path) == 1
  assert sorted(p.name for p in a.iterdir() if p.suffix not in ('.srt', '.ass') and not p.name.endswith('_overlay.avi')) == ["drive_080216.json", "drive_080216_left.avi", "drive_080216_rear.avi"]
  assert _frames(a / "drive_080216_left.avi") == f and _frames(a / "drive_080216_rear.avi") == f
  meta = json.loads((a / "drive_080216.json").read_text())
  assert meta['left']['frames'] == 20 and meta['left']['start_wall'] == 1000.0  # the first recording's start


def test_upload_joins_the_trip_first(tmp_path):
  _drive(tmp_path, "rec_00000001--20261202_092855", [_jpeg(1)] * 10)
  _drive(tmp_path, "rec_00000002--20261202_093006", [_jpeg(2)] * 10)  # rebooted in between
  calls = []
  assert upload.upload_all(tmp_path, is_enabled=lambda: True, lock_path=str(tmp_path / 'lock'),
                           run=lambda cmd: calls.append(cmd) or 0, status_path=str(tmp_path / "s")) is True
  assert [c[3] for c in calls] == ["gdrive:comma-dashcam/2026-12-02_09-28-55.avi",  # and its date, time and speed
                                   "gdrive:comma-dashcam/2026-12-02_09-28-55_overlay.avi",
                                   "gdrive:comma-dashcam/2026-12-02_09-28-55.ass", "gdrive:comma-dashcam/2026-12-02_09-28-55.srt"]
