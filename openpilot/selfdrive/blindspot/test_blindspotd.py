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


def test_preview_size_and_mirrored(tmp_path):
  im = Image.new('RGB', (640, 480), (0, 0, 255))
  im.paste((255, 0, 0), (0, 0, 320, 480))  # left half red
  buf = io.BytesIO()
  im.save(buf, 'JPEG', quality=90)
  rgba = b.preview_rgba(buf.getvalue())
  pw, ph = b.PREVIEW_SIZE
  assert len(rgba) == pw * ph * 4
  first = rgba[:4]
  assert first[2] > 200 and first[0] < 60  # mirrored: the left edge is now blue
  p = tmp_path / "prev.rgba"
  b.write_preview(rgba, 7, path=str(p))
  w, h, n = b.PREVIEW_HEADER.unpack_from(p.read_bytes())
  assert (w, h, n) == (pw, ph, 7) and len(p.read_bytes()) == b.PREVIEW_HEADER.size + len(rgba)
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
  cut = b.SENTRY_MIN_VOLTAGE  # the readings from the first night, around the cutoff
  readings = [cut + d for d in (0.02, 0.01, -0.03, 0.05, -0.09, -0.02, -0.05)] * 40  # one every 0.5 s
  t, low_since, first_low, resets = 0.0, None, None, 0
  for v in readings:
    smooth = f.update(v, t)
    new = b.update_low_since(low_since, smooth, t)
    if low_since is not None and new is None:
      resets += 1
    low_since = new
    first_low = first_low if first_low is not None or low_since is None else t
    t += 0.5
  assert abs(smooth - sum(readings[:7]) / 7) < 0.02  # settles on the average, 0.02 V under the cutoff
  assert first_low is not None and first_low < 40.0
  assert resets == 0 and low_since == first_low  # the readings just over the cutoff no longer restart the timer
  assert b.sentry_stop_reason(None, t, off_since=0.0, low_since=low_since) is not None  # so it stops


def test_low_since_recovers_only_clearly_above():
  cut = b.SENTRY_MIN_VOLTAGE
  assert b.update_low_since(None, cut - 0.05, 5.0) == 5.0
  assert b.update_low_since(5.0, cut + 0.02, 6.0) == 5.0  # just over the cutoff: still low
  assert b.update_low_since(5.0, cut + 0.07, 7.0) is None  # really recovered (engine on, charger)
  assert b.update_low_since(None, cut + 0.02, 8.0) is None


def test_cutoff_keeps_the_battery_well_above_the_comma_shutdown():
  assert b.SENTRY_MIN_VOLTAGE >= 12.2


def test_preview_keeps_the_cameras_shape():
  assert b.preview_size((1920, 1080)) == (320, 180) and b.preview_size((1280, 720)) == (320, 180)
  assert b.preview_size((640, 480)) == (320, 240)
  assert b.preview_size(None) == b.PREVIEW_SIZE


def test_common_hub_is_the_nearest_hub_above_every_camera():
  assert b.common_hub(['3-1.3', '3-1.4.2', '3-1.4.3']) == '3-1'
  assert b.common_hub(['3-1.4.2', '3-1.4.3']) == '3-1.4'
  assert b.common_hub(['3-1', '3-1.4.2']) is None  # one straight on the comma's port: no hub above both
  assert b.common_hub(['3-1.3', '4-1.2']) is None  # different buses
  assert b.common_hub(['3-1.3', 'x; reboot']) is None
  assert b.common_hub([]) is None


def test_hub_reset_only_when_every_camera_is_stuck():
  slots = {r: b.CamSlot(r, p) for r, p in (('left', '3-1.3'), ('right', '3-1.4.2'), ('rear', '3-1.4.3'))}
  assert not b.all_cameras_stuck(slots)
  for sl in slots.values():
    sl.fail_streak = b.HUB_RESET_STREAK
  assert b.all_cameras_stuck(slots)
  slots['right'].cam = object()  # one still streaming: it's not the hub
  assert not b.all_cameras_stuck(slots)
  assert not b.all_cameras_stuck({'left': slots['left']})  # one camera: its own reset handles it


def test_reset_hub_needs_the_hub_in_sysfs(tmp_path):
  assert not b.reset_hub('3-1', sys_usb=tmp_path)


def test_raise_usbfs_memory_leaves_a_high_or_no_cap(tmp_path):
  cap = tmp_path / 'usbfs_memory_mb'
  cap.write_text('0\n')
  assert b.raise_usbfs_memory(str(cap)) == 0  # no cap: left alone
  cap.write_text('512\n')
  assert b.raise_usbfs_memory(str(cap)) == 512
  assert b.raise_usbfs_memory(str(tmp_path / 'missing')) is None


def test_one_stuck_camera_restarts_the_recorder():
  slots = {r: b.CamSlot(r, p) for r, p in (('left', '3-1.3'), ('right', '3-1.4.2'))}
  assert not b.camera_stuck(slots)
  slots['right'].fail_streak = b.CAM_RESTART_STREAK
  assert b.camera_stuck(slots)
  assert not b.all_cameras_stuck(slots)  # the left is fine: no hub reconnect, just the restart


def test_drops_carry_over_only_a_restart(tmp_path):
  path = str(tmp_path / 'drops.json')
  assert b.load_drops(100.0, path) == 0  # nothing saved yet
  b.save_drops(5, None, path)
  assert b.load_drops(100.0, path) == 0  # the last recorder just stopped: a new drive
  b.save_drops(5, 90.0, path)
  assert b.load_drops(100.0, path) == 5  # it restarted itself 10 s ago: same drive
  assert b.load_drops(90.0 + b.DROPS_CARRY_S + 1, path) == 0
