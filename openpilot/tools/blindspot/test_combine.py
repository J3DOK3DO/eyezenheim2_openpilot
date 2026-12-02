import io
import json
import shutil
import subprocess

import pytest
from PIL import Image

from openpilot.selfdrive.blindspot import stitch
from openpilot.selfdrive.blindspot.avi import MjpegAviWriter
from openpilot.tools.blindspot import combine


def _jpeg(color):
  buf = io.BytesIO()
  Image.new('RGB', (64, 48), color).save(buf, 'JPEG')
  return buf.getvalue()


def test_offsets_exact_only_when_every_camera_has_it():
  meta = {'left': {'start_wall': 100.25, 'start_hms': '235959'}, 'rear': {'start_wall': 100.0, 'start_hms': '235959'},
          'right': {'start_wall': None, 'start_hms': '000001'}}
  assert combine.camera_offsets(meta) == {'left': 0.0, 'rear': 0.0, 'right': 2.0}  # past midnight, to the second
  meta['right']['start_wall'] = 101.5
  assert combine.camera_offsets(meta) == {'left': 0.25, 'rear': 0.0, 'right': 1.5}


@pytest.mark.skipif(not shutil.which('ffmpeg') or not shutil.which('ffprobe'), reason="needs ffmpeg")
def test_combines_three_joined_cameras(tmp_path):
  rec = tmp_path / "rec_00000031--20261205_152948"
  rec.mkdir()
  colors = {'left': (255, 0, 0), 'rear': (0, 255, 0), 'right': (0, 0, 255)}
  for cam, color in colors.items():
    first = '152950' if cam == 'right' else '152948'  # right starts 2 s late: black first
    for name in (f'{cam}_0000_{first}.avi', f'{cam}_0001_153048.avi'):
      w = MjpegAviWriter(rec / name, 64, 48, 10)
      for _ in range(20):
        w.write(_jpeg(color))
      w.close()
  stitch.stitch_dir(rec)
  out = tmp_path / 'combined.mp4'
  assert combine.main([str(rec), '--height', '120', '-o', str(out)]) == 0
  probe = json.loads(subprocess.run(['ffprobe', '-v', 'error', '-show_streams', '-show_format', '-of', 'json', str(out)],
                                    capture_output=True, text=True, check=True).stdout)
  v = probe['streams'][0]
  assert (v['width'], v['height']) == (3 * 212, 120)
  assert 5.5 < float(probe['format']['duration']) < 6.5  # 4 s of video, the right camera 2 s later

  def pixel(t, x):
    raw = subprocess.run(['ffmpeg', '-v', 'error', '-ss', str(t), '-i', str(out), '-frames:v', '1', '-vf',
                          f'crop=2:2:{x}:60,scale=1:1', '-f', 'rawvideo', '-pix_fmt', 'rgb24', '-'], capture_output=True).stdout
    return tuple(raw[:3])
  assert pixel(0.5, 106)[0] > 200            # left: red from the start
  assert max(pixel(0.5, 530)) < 40           # right: black before it started
  assert pixel(3.0, 530)[2] > 200            # right: blue once it did
  assert pixel(3.0, 318)[1] > 200            # rear in the middle


@pytest.mark.skipif(not shutil.which('ffmpeg'), reason="needs ffmpeg")
def test_grid_with_a_missing_camera(tmp_path):
  rec = tmp_path / "rec_00000032--20261205_100000"
  rec.mkdir()
  for cam in ('left', 'rear'):
    w = MjpegAviWriter(rec / f'{cam}_0000_100000.avi', 64, 48, 10)
    for _ in range(10):
      w.write(_jpeg((200, 200, 200)))
    w.close()
  stitch.stitch_dir(rec)
  out = tmp_path / 'grid.mp4'
  assert combine.main([str(rec), '--layout', 'grid', '--height', '90', '--mirror-rear', '-o', str(out)]) == 0
  assert out.stat().st_size > 0
