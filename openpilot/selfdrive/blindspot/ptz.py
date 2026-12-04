"""Move a gimbal camera (OBSBOT): pan left or right, tilt up or down, zoom in or out, or point it straight ahead.

The recorder (blindspotd) holds the camera, so it does the moving: a command is a small file it picks up within a
fraction of a second, and it answers in another. On the comma:

  python -m openpilot.selfdrive.blindspot.ptz left      (or right, up, down, zoom_in, zoom_out, center)

It moves the camera that can (with several, the rear one first), 15 degrees a step across, 10 up or down, a fifth of
the zoom range. The recorder points it straight ahead again whenever it (re)opens the camera. The voice assistant
will use send() too.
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
PREFER = ('rear', None, 'left', 'right')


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
  cams = [slots[r].cam for r in PREFER if r in slots and slots[r].cam is not None and getattr(slots[r].cam, 'can_move', False)]
  if not cams:
    res = {'ok': False, 'msg': "no camera that can pan or tilt is recording"}
  else:
    try:
      pan, tilt, zoom = cams[0].ptz(cmd.get('action', ''))
      res = {'ok': True, 'msg': f"{cmd.get('action')}: pan {pan} deg, tilt {tilt} deg, zoom {zoom}"}
    except Exception as e:
      res = {'ok': False, 'msg': f"{cmd.get('action')}: {e}"}
  res['id'] = cmd['id']
  try:
    _write(result_path, res)
  except OSError:
    pass
  return res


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
