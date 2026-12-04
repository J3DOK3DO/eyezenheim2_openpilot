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

  def point(self, deg):
    self.pans.append(deg)
    return deg


def test_follow_the_blinker_and_back_ahead():
  f, cam = ptz.Follow(), FakeCam()
  assert f.update(1, True, False, 0, 0.0, cam) == -45   # left blinker: turn left
  assert f.update(1, True, False, 0, 0.5, cam) is None  # still signalling: no new move
  assert f.update(1, False, False, 0, 1.0, cam) is None  # blinker off: wait
  assert f.update(1, False, False, 0, 2.9, cam) is None
  assert f.update(1, False, False, 0, 3.1, cam) == 0     # 2 s later: ahead
  assert f.update(1, False, True, 0, 4.0, cam) == 45
  assert cam.pans == [-45, 0, 45]
  assert f.update(0, True, False, 0, 5.0, cam) is None   # off: never moves


def test_follow_the_steering_like_headlights():
  f, cam = ptz.Follow(), FakeCam()
  assert f.update(2, False, False, 30, 0.0, cam) == -10   # steering left 30 deg: camera 10 left
  assert f.update(2, False, False, 34, 0.1, cam) is None  # under 3 deg more: the motor stays
  assert f.update(2, False, False, 300, 0.2, cam) == -45  # a hard turn: at most 45
  assert f.update(2, False, False, -60, 0.3, cam) == 20   # steering right: camera right
  assert f.update(2, False, False, 2, 0.4, cam) == 0      # straight again: ahead (even a small step back to 0)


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
