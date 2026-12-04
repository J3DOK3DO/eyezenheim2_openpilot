"""Which webcam is which: left, right, rear.

Two cameras of the same model look alike to the comma, so each is known by the USB port it's plugged into (a sysfs
name like 3-1.2). The BlindspotCamPorts setting saves {"left": "3-1.2", "right": "3-1.3", ...}. With one camera
there's nothing to tell apart: it records as before, unnamed (drive_<time>.avi). With two or more, each records its
own video (drive_<time>_left.avi, ...).

Telling them apart, once (car off, sentry mode off, so the recorder isn't using the cameras):

  python -m openpilot.selfdrive.blindspot.cameras list            # what's plugged in, and which is which
  python -m openpilot.selfdrive.blindspot.cameras identify left   # cover the LEFT camera with your hand first
  python -m openpilot.selfdrive.blindspot.cameras set right 3-1.3 # or by port, by hand
  python -m openpilot.selfdrive.blindspot.cameras clear

identify grabs a second of video from every camera; the darkest one is the covered one. With two cameras, the other
one gets the other side (identify left: the other is right). Cameras not set up yet are named in port order.
"""
import argparse
import io
import json
import sys
import time

from openpilot.common.params import Params

PARAM = "BlindspotCamPorts"
ROLES = ('left', 'right', 'rear', 'front')  # front: set by hand (cameras set front <port>), e.g. a gimbal OBSBOT
OTHER_SIDE = {'left': 'right', 'right': 'left'}


def saved_roles(params=None) -> dict[str, str]:
  """{role: port} as saved."""
  try:
    raw = (params or Params()).get(PARAM)
    d = json.loads(raw) if raw else {}
    return {k: str(v) for k, v in d.items() if k in ROLES}
  except Exception:
    return {}


def save_roles(roles: dict[str, str], params=None) -> None:
  (params or Params()).put(PARAM, json.dumps({k: v for k, v in roles.items() if k in ROLES}))


def assign(ports: list[str], saved: dict[str, str]) -> dict[str | None, str]:
  """{role: port} for the cameras plugged in. One camera: {None: port} (unnamed, as with a single camera always).
  Several: the saved roles of the ones plugged in, then the rest in port order to the roles still free."""
  ports = sorted(ports)
  if len(ports) <= 1:
    return {None: ports[0]} if ports else {}
  out: dict[str | None, str] = {r: p for r, p in saved.items() if p in ports}
  free = [r for r in ROLES if r not in out]
  for p in ports:
    if p not in out.values() and free:
      out[free.pop(0)] = p
  return out


def brightness(jpeg: bytes) -> float:
  from PIL import Image
  img = Image.open(io.BytesIO(jpeg))
  img.draft('L', (80, 60))
  px = img.convert('L').resize((40, 30)).tobytes()
  return sum(px) / len(px)


def grab(cam_info: dict, seconds: float = 3.0) -> list[bytes]:
  """grab_once(), and if that fails, again with single-transaction USB packets (the recorder's fallback: some cameras,
  or ports behind a hub's second chip, can't stream the bigger packets they ask for)."""
  from openpilot.tools.blindspot.uvc_grab import SAFE_PACKET
  try:
    return grab_once(cam_info, seconds)
  except Exception:
    return grab_once(cam_info, seconds, max_packet=SAFE_PACKET)


def grab_once(cam_info: dict, seconds: float = 3.0, max_packet: int | None = None) -> list[bytes]:
  """A few frames from one camera (the recorder must not be using it), asked for as the recorder does (720p, 30 fps).
  Raises with the camera's own reason when it sends nothing."""
  import subprocess
  import os
  import usb1
  from openpilot.tools.blindspot.uvc_grab import Camera, FrameAssembler
  node = f"/dev/bus/usb/{cam_info['bus']:03d}/{cam_info['dev']:03d}"
  if os.path.exists(node) and not os.access(node, os.R_OK | os.W_OK):  # as the recorder does: usbfs is root-only
    subprocess.run(['sudo', '-n', 'chmod', '666', node], check=False, timeout=5, capture_output=True)
  ctx = usb1.USBContext()
  asm = FrameAssembler()
  cam = Camera(usb1, ctx, cam_info['vid'], cam_info['pid'], ((1280, 720), (640, 480)), 30, asm,
               verbose=False, recenter=False, where=(cam_info['bus'], cam_info['dev']), max_packet=max_packet)
  try:
    cam.start()
    end = time.monotonic() + seconds
    while time.monotonic() < end and not cam.failed:
      ctx.handleEventsTimeout(tv=0.1)
  finally:
    cam.close()
    time.sleep(0.5)  # let it settle before the next camera on the same hub
  if not asm.frames:
    raise OSError(getattr(cam, 'fail_reason', '') or "it sent no picture")
  return list(asm.frames[-5:])  # the last ones: a camera's first frames can be dark while its exposure settles


def darkest(levels: dict[str, float]) -> str | None:
  """The port of the covered camera: clearly darker than all the others."""
  if len(levels) < 2:
    return None
  ranked = sorted(levels, key=levels.get)
  return ranked[0] if levels[ranked[0]] < 0.6 * levels[ranked[1]] else None


def main(argv: list[str] | None = None) -> None:
  from openpilot.tools.blindspot.uvc_grab import find_uvc_cameras, recorder_running
  ap = argparse.ArgumentParser(description="Which webcam is left, right or rear.")
  sub = ap.add_subparsers(dest='cmd', required=True)
  sub.add_parser('list')
  idf = sub.add_parser('identify', help='cover that camera with your hand, then run this')
  idf.add_argument('role', choices=ROLES)
  st = sub.add_parser('set')
  st.add_argument('role', choices=ROLES)
  st.add_argument('port')
  sub.add_parser('clear')
  args = ap.parse_args(argv)
  params = Params()
  found = find_uvc_cameras()
  roles = saved_roles(params)
  if args.cmd == 'clear':
    params.remove(PARAM)
    print("cleared: cameras are named in port order until set again")
    return
  if args.cmd == 'set':
    roles = {r: p for r, p in roles.items() if p != args.port}
    roles[args.role] = args.port
    save_roles(roles, params)
    print(f"{args.role}: port {args.port}")
    return
  if args.cmd == 'identify':
    if recorder_running():
      sys.exit("the recorder is using the cameras: turn the car off (and sentry mode off) first")
    if len(found) < 2:
      sys.exit(f"{len(found)} camera(s) plugged in: nothing to tell apart")
    levels, failed = {}, []
    for c in found:
      try:
        frames, why = grab(c), ""
      except Exception as e:
        frames, why = [], f"{type(e).__name__}: {e}"
      if not frames:
        failed.append(c['port'])
        print(f"  port {c['port']}: couldn't get a picture ({why})")
        continue
      levels[c['port']] = sum(brightness(f) for f in frames) / len(frames)
      print(f"  port {c['port']}: brightness {levels[c['port']]:.0f} ({len(frames)} frames)")
    if failed:
      sys.exit("a camera sent no picture, so nothing was changed: check its cable (plugged straight into the hub, " +
               "no adapter) and try again")
    port = darkest(levels)
    if port is None:
      sys.exit("no camera was clearly darker: cover the lens fully with your hand and try again")
    roles = {r: p for r, p in roles.items() if p != port}
    roles[args.role] = port
    other = OTHER_SIDE.get(args.role)
    rest = [c['port'] for c in found if c['port'] != port]
    if other and len(found) == 2 and roles.get(other) not in rest:
      roles = {r: p for r, p in roles.items() if p != rest[0]}
      roles[other] = rest[0]
    save_roles(roles, params)
    print(f"{args.role}: port {port}" + (f", {other}: port {roles[other]}" if other in roles else ""))
    return
  now = assign([c['port'] for c in found], roles)
  print(f"{len(found)} camera(s) plugged in")
  for c in found:
    role = next((r for r, p in now.items() if p == c['port']), None)
    tag = 'only camera (unnamed)' if role is None else role + ('' if roles.get(role) == c['port'] else ' (by port order)')
    print(f"  port {c['port']}  {c['vid']:04x}:{c['pid']:04x}  {tag}")


if __name__ == '__main__':
  main()
