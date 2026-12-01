import io
import struct

from PIL import Image

from openpilot.selfdrive.blindspot import blindspotd as b


def test_find_usb_node(tmp_path):
  for name, vid, pid, bus, dev in (("1-1", "2c7c", "6007", 1, 2), ("3-1.1", "0c45", "636b", 3, 61)):
    d = tmp_path / name
    d.mkdir()
    for f, v in (("idVendor", vid), ("idProduct", pid), ("busnum", str(bus)), ("devnum", str(dev))):
      (d / f).write_text(v + "\n")
  (tmp_path / "usb1").mkdir()  # a root hub without the files
  assert b.find_usb_node(0x0c45, 0x636b, tmp_path) == "/dev/bus/usb/003/061"
  assert b.find_usb_node(0x1234, 0x5678, tmp_path) is None


def test_preview_is_small_and_mirrored(tmp_path):
  im = Image.new('RGB', (640, 480), (0, 0, 255))
  im.paste((255, 0, 0), (0, 0, 320, 480))  # left half red
  buf = io.BytesIO()
  im.save(buf, 'JPEG', quality=90)
  rgba = b.preview_rgba(buf.getvalue())
  assert len(rgba) == 160 * 120 * 4
  first = rgba[:4]
  assert first[2] > 200 and first[0] < 60  # mirrored: the left edge is now blue
  p = tmp_path / "prev.rgba"
  b.write_preview(rgba, 7, path=str(p))
  w, h, n = b.PREVIEW_HEADER.unpack_from(p.read_bytes())
  assert (w, h, n) == (160, 120, 7) and len(p.read_bytes()) == b.PREVIEW_HEADER.size + len(rgba)
  assert b.preview_rgba(b"not a jpeg") is None
  assert struct.calcsize('<HHI') == b.PREVIEW_HEADER.size


def test_reopen_backoff():
  assert [b.reopen_delay(n) for n in range(9)] == [0.0, 0.5, 1.0, 2.0, 4.0, 8.0, 16.0, 30.0, 30.0]


def test_sentry_stop_reason():
  assert b.sentry_stop_reason(None, 100.0, off_since=0.0, low_since=None) is None
  assert "battery" in b.sentry_stop_reason(None, 100.0, off_since=0.0, low_since=100.0 - b.SENTRY_LOW_S)
  assert b.sentry_stop_reason(None, 100.0, off_since=0.0, low_since=90.0) is None  # a dip, not a trend
  assert "hours" in b.sentry_stop_reason(None, b.SENTRY_MAX_S + 1.0, off_since=0.0, low_since=None)


def test_voltage_filter_ignores_bounce():
  f = b.VoltageFilter(tau=30.0)
  readings = [11.92, 11.91, 11.87, 11.95, 11.81, 11.88, 11.85] * 20  # one every 0.5 s, like the drive tonight
  t, low_from, back_above = 0.0, None, False
  for v in readings:
    smooth = f.update(v, t)
    if smooth < b.SENTRY_MIN_VOLTAGE:
      low_from = t if low_from is None else low_from
    elif low_from is not None:
      back_above = True
    t += 0.5
  assert abs(smooth - sum(readings[:7]) / 7) < 0.02  # settles on the average, 11.88 V
  assert low_from is not None and low_from < 40.0  # goes below the cutoff within ~a smoothing time
  assert not back_above  # and the 11.95 readings no longer restart the timer
