"""Move a gimbal camera (OBSBOT): pan left or right, tilt up or down, zoom in or out, or point it straight ahead.

The recorder (blindspotd) holds the camera, so it does the moving: a command is a small file it picks up within a
fraction of a second, and it answers in another. On the comma:

  python -m openpilot.selfdrive.blindspot.ptz left      (or right, up, down, zoom_in, zoom_out, center)

It moves the camera that can (with several, the rear one first), 15 degrees a step across, 10 up or down, a fifth of
the zoom range. The recorder points it straight ahead again whenever it (re)opens the camera. The voice assistant
will use send() too.

BlindspotCamFollow: 1, it turns 45 degrees toward the side you signal and back ahead 2 s after; 2, it turns with
the steering wheel (a third as far, at most 45 degrees), like headlights that follow the steering.
"""
import json
import os
import sys
import time
import uuid
from pathlib import Path

from openpilot.tools.blindspot.uvc_grab import PTZ_ACTIONS

COMMAND_PATH = Path('/dev/shm/blindspot_ptz.json')
RESULT_PATH = Path('/dev/shm/blindspot_ptz_result.json')
PREFER = ('front', 'rear', None, 'left', 'right')
FOLLOW_PARAM = "BlindspotCamFollow"  # 0 off, 1 the blinker, 2 the steering
FOLLOW_DEG = 45  # blinker: how far it turns toward the side signalled; steering: the most it turns
FOLLOW_BACK_S = 2.0  # blinker: straight ahead again this long after the blinker stops
STEER_PER_DEG = 3.0  # steering: the camera turns 1 degree per 3 of the steering wheel (135 wheel: 45, the most)
STEER_MIN_MOVE = 3  # steering: don't move the motor for less than this (degrees)


def _write(path: Path, data: dict) -> None:
  tmp = path.with_name(path.name + '.tmp')
  tmp.write_text(json.dumps(data))
  os.replace(tmp, path)


def send(action: str, timeout: float = 3.0, command_path: Path = COMMAND_PATH, result_path: Path = RESULT_PATH) -> dict:
  """Ask the recorder to move the camera; its answer, {'ok': bool, 'msg': str}."""
  if action not in PTZ_ACTIONS:
    return {'ok': False, 'msg': f"unknown action {action!r}: one of {', '.join(PTZ_ACTIONS)}"}
  cid = uuid.uuid4().hex
  _write(command_path, {'id': cid, 'action': action})
  end = time.monotonic() + timeout
  while time.monotonic() < end:
    try:
      res = json.loads(result_path.read_text())
      if res.get('id') == cid:
        return res
    except (OSError, ValueError):
      pass
    time.sleep(0.05)
  return {'ok': False, 'msg': "no answer from the recorder (is it running, with the camera plugged in?)"}


def take(command_path: Path = COMMAND_PATH) -> dict | None:
  """The recorder's side: the waiting command, if any (and it's taken: a command runs once)."""
  try:
    cmd = json.loads(command_path.read_text())
  except (OSError, ValueError):
    return None
  try:
    command_path.unlink()
  except OSError:
    pass
  return cmd if isinstance(cmd, dict) and 'id' in cmd else None


def run(cmd: dict, slots: dict, result_path: Path = RESULT_PATH) -> dict:
  """Do `cmd` on the first camera that can move (rear first) and write the answer."""
  cam = mover(slots)
  if cam is None:
    res = {'ok': False, 'msg': "no camera that can pan or tilt is recording"}
  else:
    try:
      pan, tilt, zoom = cam.ptz(cmd.get('action', ''))
      res = {'ok': True, 'msg': f"{cmd.get('action')}: pan {pan} deg, tilt {tilt} deg, zoom {zoom}"}
    except Exception as e:
      res = {'ok': False, 'msg': f"{cmd.get('action')}: {e}"}
  res['id'] = cmd['id']
  try:
    _write(result_path, res)
  except OSError:
    pass
  return res


def mover(slots: dict):
  """The camera that can pan (rear first), or None."""
  return next((slots[r].cam for r in PREFER if r in slots and slots[r].cam is not None
               and getattr(slots[r].cam, 'can_move', False)), None)


class Follow:
  """BlindspotCamFollow. Blinker (1): the gimbal camera turns FOLLOW_DEG toward the side being signalled, and back
  ahead FOLLOW_BACK_S after the blinker stops. Steering (2), like headlights that follow the steering: it turns with
  the steering wheel, a third as far, at most FOLLOW_DEG. It moves only when what it wants changes, so a command
  in between stays put until then."""

  def __init__(self):
    self.target = 0  # degrees the camera was last sent to
    self.off_since: float | None = None

  def want(self, mode: int, left: bool, right: bool, steer_deg: float, now: float) -> int:
    if mode == 2:
      pan = round(max(-FOLLOW_DEG, min(FOLLOW_DEG, -steer_deg / STEER_PER_DEG)))  # steering + is to the left
      pan = 0 if abs(pan) < STEER_MIN_MOVE else pan  # near straight: straight ahead
      return pan if abs(pan - self.target) >= STEER_MIN_MOVE or (pan == 0 and self.target != 0) else self.target
    if left != right:
      self.off_since = None
      return -FOLLOW_DEG if left else FOLLOW_DEG
    if self.off_since is None:
      self.off_since = now
    return 0 if now - self.off_since >= FOLLOW_BACK_S else self.target

  def update(self, mode: int, left: bool, right: bool, steer_deg: float, now: float, cam) -> int | None:
    """Turn `cam` if mode asks for a new direction; the pan it took, else None."""
    if mode not in (1, 2):
      return None
    want = self.want(mode, left, right, steer_deg, now)
    if want == self.target or cam is None:
      return None
    self.target = want
    try:
      return cam.point(want)
    except Exception:
      return None


def main(argv=None) -> int:
  argv = sys.argv[1:] if argv is None else argv
  if len(argv) != 1:
    print(f"usage: python -m openpilot.selfdrive.blindspot.ptz {{{','.join(PTZ_ACTIONS)}}}")
    return 2
  res = send(argv[0])
  print(res['msg'])
  return 0 if res['ok'] else 1


if __name__ == '__main__':
  sys.exit(main())
