"""Move a gimbal camera (OBSBOT): pan left or right, tilt up or down, zoom in or out, or point it straight ahead.

The recorder (blindspotd) holds the camera, so it does the moving: a command is a small file it picks up within a
fraction of a second, and it answers in another. On the comma:

  python -m openpilot.selfdrive.blindspot.ptz left      (or right, up, down, zoom_in, zoom_out, center)

It moves the camera that can (with several, the rear one first), 15 degrees a step across, 10 up or down, a fifth of
the zoom range. The recorder points it straight ahead again whenever it (re)opens the camera. The voice assistant
will use send() too.

BlindspotCamFollow: 1, it turns 45 degrees toward the side you signal and back ahead 2 s after; 2, it turns with
the steering wheel (a third as far, at most 45 degrees, in smooth 15-degree moves), like headlights that follow the
steering; 3, both (the blinker while it's on).

Each tap of the steering wheel's distance button (it still changes the following distance) tilts it to the next
position: 15, 30, 45 up, back level, 15, 30 down, back level, and round. A hold (Experimental mode) doesn't.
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
FOLLOW_PARAM = "BlindspotCamFollow"  # 0 off, 1 the blinker, 2 the steering, 3 both (the blinker first)
FOLLOW_DEG = 90  # steering: the most it turns (45 barely moved at a corner; 120 panned too much)
BLINKER_DEG = 60  # blinker: how far it turns toward the side signalled
FOLLOW_BACK_S = 2.0  # blinker: straight ahead again this long after the blinker stops
STEER_PER_DEG = 1.5  # steering: the camera turns 1 degree per 1.5 of the steering wheel (135 wheel: 90, the most)
STEER_DEADBAND = 20  # steering wheel degrees: less than this (lane keeping, gentle curves) keeps it straight ahead
# steering, smooth like the blinker: the motor glides nicely through one big move but jerks through many small ones,
# so the steering is smoothed and the camera moves in 15-degree steps (0, 15, ... 90 each way), at most every 0.3 s
STEER_SMOOTH_S = 0.4  # time constant of the steering's smoothing (0.8 lagged about a second)
STEER_STEP = 15  # degrees between the camera's positions
STEER_HYSTERESIS = 12  # move to the next position only once the smoothed angle is this far past the current one
STEER_MIN_GAP_S = 0.3  # seconds between moves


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
  """BlindspotCamFollow. Blinker (1): the gimbal camera turns BLINKER_DEG toward the side being signalled, and back
  ahead FOLLOW_BACK_S after the blinker stops. Steering (2), like headlights that follow the steering: it turns with
  the (smoothed) steering wheel, 1 degree per STEER_PER_DEG, at most FOLLOW_DEG, in STEER_STEP steps at most once a
  STEER_MIN_GAP_S. Both (3): the blinker while it's on (and FOLLOW_BACK_S after), the steering otherwise; turning a
  corner with the blinker on, the steering takes it further that way once it asks for more. It moves only when
  what it wants changes, so a command in between stays put until then."""

  def __init__(self):
    self.target = 0  # degrees the camera was last sent to
    self.off_since: float | None = None
    self.steer: float | None = None  # smoothed steering angle
    self.last_t: float | None = None
    self.moved_t = -1e9

  def _steering(self, steer_deg: float, now: float) -> int:
    dt = 0.0 if self.last_t is None else max(0.0, now - self.last_t)
    a = 1.0 if self.steer is None else min(1.0, dt / STEER_SMOOTH_S)
    self.steer = steer_deg if self.steer is None else self.steer + a * (steer_deg - self.steer)
    wheel = 0.0 if abs(self.steer) < STEER_DEADBAND else self.steer
    raw = max(-FOLLOW_DEG, min(FOLLOW_DEG, -wheel / STEER_PER_DEG))  # steering + is to the left
    if abs(raw - self.target) < STEER_HYSTERESIS or now - self.moved_t < STEER_MIN_GAP_S:
      return self.target
    return int(max(-FOLLOW_DEG, min(FOLLOW_DEG, STEER_STEP * round(raw / STEER_STEP))))

  def want(self, mode: int, left: bool, right: bool, steer_deg: float, now: float) -> int:
    steering = self._steering(steer_deg, now) if mode in (2, 3) else 0
    self.last_t = now
    if mode == 2:
      return steering
    if left != right:
      self.off_since = None
      side = -BLINKER_DEG if left else BLINKER_DEG
      if mode == 3 and steering * side > 0 and abs(steering) > abs(side):
        return steering  # turning a corner that way: further than the blinker alone
      return side
    if self.off_since is None:
      self.off_since = now
    if now - self.off_since < FOLLOW_BACK_S:
      return self.target
    return steering if mode == 3 else 0

  def update(self, mode: int, left: bool, right: bool, steer_deg: float, now: float, cam) -> int | None:
    """Turn `cam` if mode asks for a new direction; the pan it took, else None."""
    if mode not in (1, 2, 3):
      return None
    want = self.want(mode, left, right, steer_deg, now)
    if want == self.target or cam is None:
      return None
    self.target, self.moved_t = want, now
    try:
      return cam.point(want)
    except Exception:
      return None


SWEEP = (0, 15, 30, 45, 30, 15, 0, -15, -30, -15)  # tilt (+ up): a tap moves to the next, up to 45 and down to -30
TAP_MAX_S = 0.45  # a press of the distance button shorter than this is a tap (sunnypilot: a 0.5 s hold switches
                  # Experimental mode, and that release mustn't move the camera)


class DistanceTap:
  """Taps of the steering wheel's distance button (it still changes the following distance as always), from
  carState.buttonEvents."""

  def __init__(self):
    self.down_at: float | None = None

  def update(self, button_events, now: float) -> bool:
    tapped = False
    for be in button_events:
      if str(be.type) != 'gapAdjustCruise':
        continue
      if be.pressed:
        self.down_at = now
      else:
        tapped = tapped or (self.down_at is not None and now - self.down_at < TAP_MAX_S)
        self.down_at = None
    return tapped


class Sweep:
  """Each tap tilts the gimbal camera to the next position in SWEEP: 15 degrees up at a time to 45, back down
  through level to 30 down, and round again (the pan stays where it is)."""

  def __init__(self):
    self.i = 0

  def tap(self, cam) -> int | None:
    if cam is None:
      return None
    self.i = (self.i + 1) % len(SWEEP)
    try:
      return cam.point(tilt_deg=SWEEP[self.i])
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
