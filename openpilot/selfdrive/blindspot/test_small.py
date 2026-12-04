from io import BytesIO

from PIL import Image

from openpilot.selfdrive.blindspot import small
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
