"""Wet roads trigger from the Accord's wiper stalk (STALK_STATUS 0x374, byte 6 bits 4-5)."""
from openpilot.selfdrive.car.honda_objectd import WIPER_HOLD, WiperWatch


def frame(switch: int) -> bytes:
  return bytes([0, 0, 0, 0, 0, 0, (switch & 0x3) << 4 | 0x05, 0])  # neighbouring bits set: only bits 4-5 count


def test_wipers_on_for_hold_time_turns_on_wet_once():
  w = WiperWatch()
  fired = [w.update(frame(1), t / 10) for t in range(int(WIPER_HOLD * 10) + 20)]
  assert fired.count(True) == 1 and w.wet
  assert fired.index(True) == int(WIPER_HOLD * 10)


def test_short_use_and_off_dont_count():
  w = WiperWatch()
  for t in range(10):  # 1 s on, then off: a quick swipe
    assert not w.update(frame(1), t / 10)
  for t in range(10, 100):
    assert not w.update(frame(0), t / 10)
  assert not w.wet
  for t in range(100, 125):  # on again: the hold restarts
    assert not w.update(frame(2), t / 10)
  assert not w.wet


def test_stays_wet_after_wipers_off():
  w = WiperWatch()
  for t in range(50):
    w.update(frame(3), t / 10)
  assert w.wet
  assert not w.update(frame(0), 10.0)
  assert w.wet
