import math
import struct
import threading
import types

from openpilot.selfdrive.blindspot import ptz
from openpilot.tools.blindspot import uvc_grab as u

LO, HI = (-468000, -324000, 0), (468000, 324000, 100)  # +-130 deg pan, +-90 tilt, zoom 0-100


def test_steps_and_limits():
  assert u.ptz_target('left', (0, 0, 0), LO, HI) == (54000, 0, 0)  # the OBSBOT: + pan is left
  assert u.ptz_target('up', (0, 0, 0), LO, HI) == (0, 36000, 0)
  assert u.ptz_target('right', (-460000, 0, 0), LO, HI) == (-468000, 0, 0)  # at the end stop
  assert u.ptz_target('zoom_in', (0, 0, 0), LO, HI) == (0, 0, 20)
  assert u.ptz_target('zoom_out', (0, 0, 10), LO, HI) == (0, 0, 0)
  assert u.ptz_target('center', (90000, -36000, 60), LO, HI) == (0, 0, 0)


class FakeHandle:
  def __init__(self):
    self.cur = {u.CT_PANTILT_ABSOLUTE: struct.pack('<ii', 0, 0), u.CT_ZOOM_ABSOLUTE: struct.pack('<H', 0)}
    self.writes = []

  def controlRead(self, rt, req, value, index, length, timeout):
    sel = value >> 8
    if req == u.GET_CUR:
      return self.cur[sel]
    lo_hi = LO if req == u.GET_MIN else HI
    return struct.pack('<ii', *lo_hi[:2]) if sel == u.CT_PANTILT_ABSOLUTE else struct.pack('<H', lo_hi[2])

  def controlWrite(self, rt, req, value, index, data, timeout):
    self.writes.append((value >> 8, data))
    self.cur[value >> 8] = data


def _cam(controls):
  cam = u.Camera.__new__(u.Camera)
  cam.handle, cam.vc_if, cam.terminal = FakeHandle(), 0, (1, controls)
  return cam


def test_camera_moves_by_uvc_controls():
  cam = _cam(1 << u.CT_PANTILT_BIT | 1 << u.CT_ZOOM_BIT)
  assert cam.can_move
  assert cam.ptz('left') == (-15, 0, 0)
  assert cam.handle.writes == [(u.CT_PANTILT_ABSOLUTE, struct.pack('<ii', 54000, 0))]
  assert cam.ptz('zoom_in') == (-15, 0, 20)
  assert not _cam(0).can_move


def test_command_round_trip_through_the_recorder(tmp_path):
  cmd_p, res_p = tmp_path / 'cmd.json', tmp_path / 'res.json'
  slots = {'left': types.SimpleNamespace(cam=types.SimpleNamespace()),  # a plain webcam: can't move
           'rear': types.SimpleNamespace(cam=_cam(1 << u.CT_PANTILT_BIT))}

  def recorder():
    for _ in range(100):
      c = ptz.take(cmd_p)
      if c:
        ptz.run(c, slots, res_p)
        return
      threading.Event().wait(0.02)
  t = threading.Thread(target=recorder)
  t.start()
  res = ptz.send('up', timeout=3, command_path=cmd_p, result_path=res_p)
  t.join()
  assert res['ok'] and 'tilt 10 deg' in res['msg']
  assert not cmd_p.exists()  # taken: it runs once
  assert ptz.send('sideways', command_path=cmd_p, result_path=res_p)['ok'] is False
  assert ptz.run({'id': 'x', 'action': 'up'}, {'left': slots['left']}, res_p)['ok'] is False


class FakeCam:
  can_move = True

  def __init__(self):
    self.pans = []

  def point(self, pan_deg=None, tilt_deg=None):
    self.pans.append(pan_deg if pan_deg is not None else ('tilt', tilt_deg))
    return pan_deg if pan_deg is not None else tilt_deg


def test_follow_the_blinker_and_back_ahead():
  f, cam = ptz.Follow(), FakeCam()
  assert f.update(1, True, False, 0, 0.0, cam) == -60   # left blinker: turn left
  assert f.update(1, True, False, 0, 0.5, cam) is None  # still signalling: no new move
  assert f.update(1, False, False, 0, 1.0, cam) is None  # blinker off: wait
  assert f.update(1, False, False, 0, 2.9, cam) is None
  assert f.update(1, False, False, 0, 3.1, cam) == 0     # 2 s later: ahead
  assert f.update(1, False, True, 0, 4.0, cam) == 60
  assert cam.pans == [-60, 0, 60]
  assert f.update(0, True, False, 0, 5.0, cam) is None   # off: never moves


def _drive(f, cam, mode, wheel, t0, t1, left=False, right=False):
  t = t0
  while t < t1:
    f.update(mode, left, right, wheel(t), t, cam)
    t = round(t + 0.1, 2)


def test_follow_the_steering_smoothly_in_few_big_moves():
  f, cam = ptz.Follow(), FakeCam()
  _drive(f, cam, 2, lambda t: 0.0, 0.0, 1.0)  # straight: nothing
  _drive(f, cam, 2, lambda t: 90.0, 1.0, 6.0)  # wheel turned 90 deg left: camera 60 left, in a few glides
  assert cam.pans[-1] == -60 and len(cam.pans) <= 4
  n = len(cam.pans)
  _drive(f, cam, 2, lambda t: 90.0 + (3 if int(t * 10) % 2 else -3), 6.0, 8.0)  # wobbling: stays put
  assert len(cam.pans) == n
  _drive(f, cam, 2, lambda t: 1.0, 8.0, 14.0)  # straight again: back ahead
  assert cam.pans[-1] == 0 and len(cam.pans) <= n + 4
  _drive(f, cam, 2, lambda t: -400.0, 14.0, 20.0)  # a hard right: at most 90
  assert cam.pans[-1] == 90


def test_both_the_blinker_wins_while_on():
  f, cam = ptz.Follow(), FakeCam()
  _drive(f, cam, 3, lambda t: 30.0, 0.0, 4.0)  # steering a little left: camera 20 left (in steps: 15)
  assert cam.pans[-1] == -15
  _drive(f, cam, 3, lambda t: 30.0, 4.0, 5.0, right=True)  # right blinker: 60 right at once
  assert cam.pans[-1] == 60
  _drive(f, cam, 3, lambda t: 30.0, 5.0, 9.0)  # blinker off: 2 s, then the steering again
  assert cam.pans[-1] == -15
  _drive(f, cam, 3, lambda t: -400.0, 9.0, 14.0, right=True)  # turning a right corner, blinker on: all the way
  assert cam.pans[-1] == 90


def test_point_turns_and_keeps_the_tilt():
  cam = _cam(1 << u.CT_PANTILT_BIT)
  cam.handle.cur[u.CT_PANTILT_ABSOLUTE] = struct.pack('<ii', 0, 36000)
  assert cam.point(45) == 45
  assert cam.handle.writes[-1] == (u.CT_PANTILT_ABSOLUTE, struct.pack('<ii', -162000, 36000))
  assert cam.point(-200) == -130  # the camera's limit


def test_the_front_camera_moves_first():
  front, rear = FakeCam(), FakeCam()
  slots = {'rear': types.SimpleNamespace(cam=rear), 'front': types.SimpleNamespace(cam=front)}
  assert ptz.mover(slots) is front


def _be(pressed, kind='gapAdjustCruise'):
  return types.SimpleNamespace(type=kind, pressed=pressed)


def test_distance_taps_step_the_camera_but_a_hold_doesnt():
  tap, sweep, cam = ptz.DistanceTap(), ptz.Sweep(), FakeCam()
  for t in (0.0, 2.0, 4.0, 6.0):  # four taps: tilt 15, 30, 45 up, then back to 30
    assert tap.update([_be(True)], t) is False
    if tap.update([_be(False)], t + 0.2):
      sweep.tap(cam)
  assert cam.pans == [('tilt', 15), ('tilt', 30), ('tilt', 45), ('tilt', 30)]
  assert tap.update([_be(True)], 10.0) is False
  assert tap.update([_be(False)], 10.8) is False  # held: Experimental mode, not the camera
  assert tap.update([_be(True, 'accelCruise')], 11.0) is False
  assert tap.update([_be(False, 'accelCruise')], 11.1) is False  # another button
  assert ptz.Sweep().tap(None) is None


def test_tilt_keeps_the_pan():
  cam = _cam(1 << u.CT_PANTILT_BIT)
  cam.handle.cur[u.CT_PANTILT_ABSOLUTE] = struct.pack('<ii', 54000, 0)
  assert cam.point(tilt_deg=30) == 30
  assert cam.handle.writes[-1] == (u.CT_PANTILT_ABSOLUTE, struct.pack('<ii', 54000, 108000))


def test_follows_the_steering_within_half_a_second():
  f, cam = ptz.Follow(), FakeCam()
  _drive(f, cam, 2, lambda t: 0.0, 0.0, 1.0)
  _drive(f, cam, 2, lambda t: 90.0, 1.0, 1.5)  # wheel turned 90 left: on its way within 0.5 s
  assert cam.pans and cam.pans[-1] <= -30


def test_lane_keeping_and_gentle_curves_keep_it_ahead():
  f, cam = ptz.Follow(), FakeCam()
  _drive(f, cam, 2, lambda t: 15.0 * math.sin(t), 0.0, 20.0)  # weaving up to 15 deg of wheel: never moves
  assert cam.pans == []
