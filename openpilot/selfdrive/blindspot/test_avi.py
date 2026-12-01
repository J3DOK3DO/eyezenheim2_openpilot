import io
import struct

from PIL import Image

from openpilot.selfdrive.blindspot.avi import MjpegAviWriter


def _jpeg(color, odd=False):
  buf = io.BytesIO()
  Image.new('RGB', (64, 48), color).save(buf, 'JPEG')
  return buf.getvalue() + (b'\0' if odd and len(buf.getvalue()) % 2 == 0 else b'')


def _chunks(data, start, end):
  out, pos = [], start
  while pos < end:
    fourcc, size = data[pos:pos + 4], struct.unpack_from('<I', data, pos + 4)[0]
    out.append((fourcc, pos, size))
    pos += 8 + size + (size & 1)
  return out


def test_avi_structure(tmp_path):
  p = tmp_path / "a.avi"
  frames = [_jpeg((255, 0, 0)), _jpeg((0, 255, 0), odd=True), _jpeg((0, 0, 255))]
  w = MjpegAviWriter(p, 64, 48, 10)
  for f in frames:
    w.write(f)
  w.close()
  d = p.read_bytes()
  assert d[:4] == b'RIFF' and d[8:12] == b'AVI ' and struct.unpack_from('<I', d, 4)[0] == len(d) - 8
  top = _chunks(d, 12, len(d))
  assert [c[0] for c in top] == [b'LIST', b'LIST', b'idx1']
  i = d.index(b'avih')
  usec, _, _, flags, total = struct.unpack_from('<5I', d, i + 8)
  assert (usec, total, flags & 0x10) == (100_000, 3, 0x10)
  assert struct.unpack_from('<2I', d, i + 8 + 32) == (64, 48)
  j = d.index(b'strh')
  assert d[j + 8:j + 16] == b'vidsMJPG' and struct.unpack_from('<I', d, j + 8 + 32)[0] == 3
  movi = top[1]
  assert d[movi[1] + 8:movi[1] + 12] == b'movi'
  data = _chunks(d, movi[1] + 12, movi[1] + 8 + movi[2])
  assert [c[0] for c in data] == [b'00dc'] * 3
  assert [d[c[1] + 8:c[1] + 8 + c[2]] for c in data] == frames
  # every frame decodes
  for f in [d[c[1] + 8:c[1] + 8 + c[2]] for c in data]:
    Image.open(io.BytesIO(f)).load()
  idx = top[2]
  entries = [struct.unpack_from('<4sIII', d, idx[1] + 8 + 16 * k) for k in range(idx[2] // 16)]
  movi_fourcc = movi[1] + 8
  assert [(e[0], e[2], e[3]) for e in entries] == [(b'00dc', c[1] - movi_fourcc, c[2]) for c in data]


def test_sync_then_cut_keeps_frames(tmp_path):
  from openpilot.selfdrive.blindspot import stitch
  p = tmp_path / "a.avi"
  w = MjpegAviWriter(p, 64, 48, 10)
  frames = [_jpeg((i * 40, 0, 0)) for i in range(5)]
  for f in frames:
    w.write(f)
  w.sync()
  # power cut: the file is never closed; a copy of what's on the storage now has every synced frame
  cut = tmp_path / "cut.avi"
  cut.write_bytes(p.read_bytes())
  assert list(stitch.read_avi(cut)[1]) == frames
  w.close()


def _rates(path):
  head = open(path, 'rb').read(4096)
  i = head.index(b'avih')
  usec, = struct.unpack_from('<I', head, i + 8)
  j = head.index(b'vidsMJPG')
  scale, rate = struct.unpack_from('<2I', head, j + 8 + 12)
  return usec, rate / scale


def test_fractional_fps(tmp_path):
  p = tmp_path / "a.avi"
  w = MjpegAviWriter(p, 64, 48, 9.3)
  w.write(b'\xff\xd8x\xff\xd9')
  w.close()
  assert _rates(p) == (107527, 9.3)


def test_measured_fps_is_written(tmp_path, monkeypatch):
  import openpilot.selfdrive.blindspot.avi as avi
  clock = [100.0]
  monkeypatch.setattr(avi.time, 'monotonic', lambda: clock[0])
  p = tmp_path / "m.avi"
  w = MjpegAviWriter(p, 64, 48, 10, measure=True)
  for _ in range(94):  # the camera's real rate: 94 frames in 10 s, though 10 fps was asked for
    w.write(b'\xff\xd8x\xff\xd9')
    clock[0] += 10 / 93
  w.close()
  usec, fps = _rates(p)
  assert abs(fps - 9.3) < 0.01 and abs(usec - 107527) < 20


def test_too_short_to_measure_keeps_the_asked_rate(tmp_path):
  p = tmp_path / "s.avi"
  w = MjpegAviWriter(p, 64, 48, 10, measure=True)
  for _ in range(3):
    w.write(b'\xff\xd8x\xff\xd9')
  w.close()
  assert _rates(p) == (100_000, 10.0)
