#!/usr/bin/env python3
"""Stage 1 of the blind-spot camera project: grab MJPEG frames from a USB (UVC) webcam without a kernel driver.

AGNOS has no uvcvideo driver (CONFIG_MEDIA_USB_SUPPORT is off), so this talks UVC to the camera directly over
libusb, which openpilot already ships for the panda. It only reads from the camera; nothing else on the device
is touched.

  sudo /usr/local/venv/bin/python3 /data/uvc_grab.py --seconds 10

Run with sudo: the camera's /dev/bus/usb node is root-only, and it gets a new node every time it reconnects.
If the camera drops off the bus mid-run (a USB reset or a power dip), it reopens it and carries on.

Saves a few frames to /data/media/0/blindspot/ and prints the frame rate, frame sizes and CPU use.
"""
import argparse
import json
import os
import resource
import struct
import sys
import time

DEFAULT_VID_PID = (0x0c45, 0x636b)  # Sonix USB 2.0 Camera
CC_VIDEO, SC_VIDEOCONTROL, SC_VIDEOSTREAMING = 0x0e, 0x01, 0x02
SET_CUR, GET_CUR, GET_MIN, GET_MAX = 0x01, 0x81, 0x82, 0x83
VS_PROBE, VS_COMMIT = 0x01, 0x02
REQ_OUT, REQ_IN = 0x21, 0xA1  # class request to an interface
VS_FORMAT_MJPEG, VS_FRAME_MJPEG = 0x06, 0x07
CS_INTERFACE = 0x24
NUM_TRANSFERS = 16  # bulk transfers queued
# Isochronous: the kernel copies each transfer into one unbroken block of its memory. 128 packets of 1 KB (128 KB,
# "order:5") stopped being found minutes into a drive, once writing video had broken memory up ("page allocation
# failure: order:5", then "usb_submit_urb returned -12" and every camera dropped). So each transfer is kept to
# ISO_TRANSFER_BYTES (32 KB: order 3, which the kernel works hard to find), and more of them keep the same ~256 ms
# queued: the stream survives the reader stalling that long (a busy CPU at startup, a slow write); 96 ms broke it.
ISO_TRANSFER_BYTES = 32 * 1024
ISO_QUEUE_PACKETS = 2048  # microframes queued (8000 a second): 256 ms
ISO_MIN_PACKETS = 8
TIMEOUT_MS = 1000
STATUS_PATH = '/dev/shm/blindspot_status.json'  # read by the driving screen's camera icon (mici/onroad/blindspot_indicator.py)
# this tool run by hand (often with sudo) keeps its status apart: a root-owned file in /dev/shm (sticky) can't be
# replaced by the recorder, which then can't tell the screen anything (sentry showed "no camera" for good)
TOOL_STATUS_PATH = '/dev/shm/uvc_grab_status.json'
STATUS_EVERY = 0.5  # s

# ---------------------------------------------------------------- descriptors


def mjpeg_frames(extra: bytes) -> tuple[int | None, dict[tuple[int, int], int]]:
  """From a VideoStreaming interface's class-specific descriptors: the MJPEG format index and
  {(width, height): frame index}. extra is the raw descriptor bytes after the interface descriptor."""
  fmt_index, frames, i = None, {}, 0
  in_mjpeg = False
  while i + 3 <= len(extra):
    length, dtype, subtype = extra[i], extra[i + 1], extra[i + 2]
    if length < 3:
      break
    d = extra[i:i + length]
    if dtype == CS_INTERFACE:
      if subtype == VS_FORMAT_MJPEG and length >= 4:
        fmt_index, in_mjpeg = d[3], True
      elif subtype == VS_FRAME_MJPEG and in_mjpeg and length >= 9:
        w, h = struct.unpack_from('<HH', d, 5)
        frames.setdefault((w, h), d[3])
      elif subtype not in (VS_FRAME_MJPEG, 0x0D):  # another format (or its frames) starts; 0x0D = color matching
        in_mjpeg = in_mjpeg and subtype not in (0x04, 0x05, 0x10, 0x11)
    i += length
  return fmt_index, frames


VC_INPUT_TERMINAL, ITT_CAMERA = 0x02, 0x0201
CT_ZOOM_ABSOLUTE, CT_PANTILT_ABSOLUTE = 0x0B, 0x0D  # control selectors; bits 9 and 11 of the camera's bmControls
CT_ZOOM_BIT, CT_PANTILT_BIT = 9, 11
# Auto-exposure priority (selector 0x03, bmControls bit 2): 1 lets the camera slow its frame rate in the dark for a
# brighter picture (an Innomaker U20 fell to ~10 fps at night), 0 holds the frame rate and the picture gets darker.
CT_AE_PRIORITY, CT_AE_PRIORITY_BIT = 0x03, 2


def steady_fps_request(terminal: int, controls: int, vc_if: int, hold: bool = True) -> tuple[int, int, bytes] | None:
  """The SET_CUR for auto-exposure priority: hold the frame rate in the dark (0; on some cameras that leaves the
  picture black), or let it drop to brighten the picture (1, the usual default). None if the camera has no such
  control. Cameras on a powered hub keep it across a comma reboot, so the recorder always sets it."""
  if not controls >> CT_AE_PRIORITY_BIT & 1:
    return None
  return (CT_AE_PRIORITY << 8, (terminal << 8) | vc_if, bytes([0 if hold else 1]))


def camera_terminal(extra: bytes) -> tuple[int, int] | None:
  """From a VideoControl interface's class-specific descriptors: (camera terminal id, its bmControls), or None.
  The camera terminal is where a webcam's pan/tilt/zoom (e.g. an OBSBOT's gimbal) are set."""
  i = 0
  while i + 3 <= len(extra):
    length = extra[i]
    if length < 3:
      break
    d = extra[i:i + length]
    if d[1] == CS_INTERFACE and d[2] == VC_INPUT_TERMINAL and length >= 15 and \
       struct.unpack_from('<H', d, 4)[0] == ITT_CAMERA:
      n = d[14]
      return d[3], int.from_bytes(d[15:15 + n], 'little')
    i += length
  return None


def recenter_requests(terminal: int, controls: int, vc_if: int) -> list[tuple[int, int, bytes]]:
  """(wValue, wIndex, data) SET_CUR requests that point a gimbal camera straight ahead: pan 0, tilt 0 (arc
  seconds). Nothing for a camera without pan/tilt."""
  if not controls >> CT_PANTILT_BIT & 1:
    return []
  return [(CT_PANTILT_ABSOLUTE << 8, (terminal << 8) | vc_if, struct.pack('<ii', 0, 0))]


PTZ_ACTIONS = ('left', 'right', 'up', 'down', 'zoom_in', 'zoom_out', 'center')
PAN_STEP, TILT_STEP = 15 * 3600, 10 * 3600  # arc seconds a step: 15 degrees across, 10 up or down
# the camera's pan value for turning right: UVC says + is clockwise, but an OBSBOT Tiny facing the road turned right
# on a step meant to go left, so here + pan means left. Everything above this works in "+ right" degrees.
PAN_RIGHT = -1
ZOOM_STEPS = 5  # zoom in or out a fifth of the camera's range a step


def ptz_target(action: str, cur: tuple[int, int, int], lo: tuple[int, int, int],
               hi: tuple[int, int, int]) -> tuple[int, int, int]:
  """(pan, tilt, zoom) after one step of `action` from `cur`, within the camera's range: the camera's own values
  (pan: PAN_RIGHT per step right), tilt + looks up."""
  pan, tilt, zoom = cur
  if action == 'center':
    pan, tilt, zoom = 0, 0, lo[2]
  elif action in ('left', 'right'):
    pan += (PAN_STEP if action == 'right' else -PAN_STEP) * PAN_RIGHT
  elif action in ('up', 'down'):
    tilt += TILT_STEP if action == 'up' else -TILT_STEP
  elif action in ('zoom_in', 'zoom_out'):
    step = max(1, (hi[2] - lo[2]) // ZOOM_STEPS)
    zoom += step if action == 'zoom_in' else -step
  else:
    raise ValueError(f"unknown action {action!r}: one of {', '.join(PTZ_ACTIONS)}")
  return tuple(min(max(v, a), b) for v, a, b in zip((pan, tilt, zoom), lo, hi, strict=True))


def pick_size(wanted: list[tuple[int, int]], offered) -> tuple[int, int] | None:
  """The first size in `wanted` that the camera offers as MJPEG, else None."""
  return next((s for s in wanted if s in offered), None)


def iso_layout(pkt: int) -> tuple[int, int]:
  """(packets per transfer, transfers) for a pkt-byte isochronous endpoint: each transfer at most ISO_TRANSFER_BYTES
  (ISO_MIN_PACKETS at least), together ISO_QUEUE_PACKETS."""
  packets = max(ISO_MIN_PACKETS, ISO_TRANSFER_BYTES // max(pkt, 1))
  return packets, -(-ISO_QUEUE_PACKETS // packets)


def packet_bytes(w_max_packet_size: int) -> int:
  """Bytes per (micro)frame of a high-speed isochronous endpoint: size bits 0-10 times (1 + extra transactions, bits 11-12)."""
  return (w_max_packet_size & 0x7FF) * (1 + ((w_max_packet_size >> 11) & 0x3))


# The fallback for a camera that keeps dropping off right after it starts: one transaction per microframe at most
# (1024 B). An old Sonix webcam asked for 1600 B/packet (two transactions) at 720p 30 fps and dropped off the bus at
# once, every time; an OBSBOT Tiny streams fine on 3072 (three), so it's not the comma: some cameras can't do it.
# MJPEG frames are far smaller than a camera's worst case (720p: ~70 kB, 2 MB/s at 30 fps; 800 B/packet carries
# 6.4 MB/s), so like Linux's uvcvideo for MJPEG cameras, the fallback doesn't take the camera's word for it.
SAFE_PACKET = 1024


def find_uvc_camera(sys_usb=None) -> tuple[int, int] | None:
  """(vendor, product) of the first USB device with a video interface (a webcam), from sysfs: the comma's own
  cameras aren't on USB, so any one found is one plugged into the hub."""
  from pathlib import Path
  root = Path(sys_usb or '/sys/bus/usb/devices')
  try:
    devs = sorted(d for d in root.iterdir() if ':' not in d.name)
  except OSError:
    return None
  for d in devs:
    try:
      # its interfaces (3-2:1.0, ...) are listed next to it
      if any((i / 'bInterfaceClass').read_text().strip() == '0e' for i in root.glob(f'{d.name}:*')):
        return int((d / 'idVendor').read_text(), 16), int((d / 'idProduct').read_text(), 16)
    except (OSError, ValueError):
      continue
  return None


def find_uvc_cameras(sys_usb=None) -> list[dict]:
  """Every USB webcam plugged in: {'port', 'vid', 'pid', 'bus', 'dev'}, by port. The port (sysfs name, e.g. 3-1.2:
  bus 3, hub port 1, its port 2) stays the same for a camera left in the same socket, so it tells two cameras of the
  same model apart; bus/dev change on every reconnect."""
  from pathlib import Path
  root = Path(sys_usb or '/sys/bus/usb/devices')
  out = []
  try:
    devs = sorted(d for d in root.iterdir() if ':' not in d.name)
  except OSError:
    return out
  for d in devs:
    try:
      if any((i / 'bInterfaceClass').read_text().strip() == '0e' for i in root.glob(f'{d.name}:*')):
        out.append({'port': d.name, 'vid': int((d / 'idVendor').read_text(), 16), 'pid': int((d / 'idProduct').read_text(), 16),
                    'bus': int((d / 'busnum').read_text()), 'dev': int((d / 'devnum').read_text())})
    except (OSError, ValueError):
      continue
  return out


def recorder_running(proc=None) -> bool:
  """blindspotd is running (onroad, or sentry mode): it has the camera, and two users knock each other off."""
  from pathlib import Path
  root = Path(proc or '/proc')
  for d in root.glob('[0-9]*'):
    try:
      if b'blindspotd' in (d / 'cmdline').read_bytes():
        return True
    except OSError:
      continue
  return False


def packet_cap(failed_in_a_row: int) -> int | None:
  """The packet limit for the next try after this many sessions in a row that died right away: none first (what the
  camera asks for), then SAFE_PACKET and none in turn, so whichever works is found within two tries."""
  return SAFE_PACKET if failed_in_a_row % 2 == 1 else None


def choose_alt(alts: list[tuple[int, int, int]], need: int, max_packet: int | None = None) -> tuple[int, int, int] | None:
  """(alt setting, endpoint, bytes per packet) with the smallest bandwidth that still carries `need` bytes per packet,
  among those of at most max_packet (None: all); asking for more than that: the biggest of those. Only when none is
  that small, from all of them."""
  pool = [a for a in alts if max_packet is None or a[2] <= max_packet] or alts
  ok = [a for a in pool if a[2] >= need]
  return min(ok, key=lambda a: a[2]) if ok else (max(pool, key=lambda a: a[2]) if pool else None)


def alt_order(alts: list[tuple[int, int, int]], need: int, max_packet: int | None = None) -> list[tuple[int, int, int]]:
  """The order to try alt settings in: choose_alt's first, then bigger ones up to max_packet, then smaller ones (biggest
  first), and the high-bandwidth ones (over max_packet) only last."""
  first = choose_alt(alts, need, max_packet)
  if first is None:
    return []
  cap = max_packet if max_packet is not None else max(a[2] for a in alts)

  def key(a):
    smaller = a[2] < first[2]
    return (a[2] > cap >= first[2], smaller, -a[2] if smaller else a[2])
  return sorted(alts, key=key)

# ---------------------------------------------------------------- probe / commit


PROBE = struct.Struct('<HBBIHHHHHII')  # UVC 1.0 fields (26 bytes); 1.1+ appends more, which we pass through untouched


def build_probe(base: bytes, fmt: int, frame: int, interval_100ns: int, quality: int | None = None) -> bytes:
  """quality: wCompQuality, 0 (smallest) .. 10000 (best). Many MJPEG cameras ignore it; some honor it."""
  f = list(PROBE.unpack_from(base.ljust(PROBE.size, b'\0')))
  f[0], f[1], f[2], f[3] = 1, fmt, frame, interval_100ns  # bmHint: keep the frame interval
  if quality is not None:
    f[0] |= 0x08  # and the compression quality
    f[6] = max(0, min(10000, quality))
  return PROBE.pack(*f) + base[PROBE.size:]


def probe_quality(probe: bytes) -> int:
  return PROBE.unpack_from(probe.ljust(PROBE.size, b'\0'))[6]


def probe_sizes(probe: bytes) -> tuple[int, int]:
  """(dwMaxVideoFrameSize, dwMaxPayloadTransferSize)."""
  f = PROBE.unpack_from(probe.ljust(PROBE.size, b'\0'))
  return f[9], f[10]

# ---------------------------------------------------------------- payloads -> frames


class FrameAssembler:
  """Joins UVC payloads into frames. Each payload: header (length, bmHeaderInfo, ...) then data.
  A frame ends on the EOF bit or when the frame-ID bit flips. Frames with the error bit are dropped."""
  def __init__(self, max_frame: int = 8 * 1024 * 1024):
    self.buf = bytearray()
    self.fid: int | None = None
    self.err = False
    self.max_frame = max_frame
    self.frames: list[bytes] = []
    self.dropped = 0

  def _finish(self):
    if self.buf:
      if self.err or not (self.buf[:2] == b'\xff\xd8'):
        self.dropped += 1
      else:
        self.frames.append(bytes(self.buf))
    self.buf, self.err = bytearray(), False

  def feed(self, payload: bytes):
    if len(payload) < 2:
      return
    hlen, info = payload[0], payload[1]
    if hlen < 2 or hlen > len(payload):
      return
    fid, eof, err = info & 0x01, info & 0x02, info & 0x40
    if self.fid is not None and fid != self.fid:
      self._finish()
    self.fid = fid
    self.err |= bool(err)
    self.buf += payload[hlen:]
    if len(self.buf) > self.max_frame:
      self.buf, self.err = bytearray(), False
      self.dropped += 1
    if eof:
      self._finish()

# ---------------------------------------------------------------- JPEG: add the standard Huffman tables if missing


_DC_L = ([0, 1, 5, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0, 0, 0], list(range(12)))
_DC_C = ([0, 3, 1, 1, 1, 1, 1, 1, 1, 1, 1, 0, 0, 0, 0, 0], list(range(12)))
_AC_L = ([0, 2, 1, 3, 3, 2, 4, 3, 5, 5, 4, 4, 0, 0, 1, 0x7d], bytes.fromhex(
  "01020300041105122131410613516107227114328191a1082342b1c11552d1f02433627282090a161718191a25262728292a3435363738393a" +
  "434445464748494a535455565758595a636465666768696a737475767778797a838485868788898a92939495969798999aa2a3a4a5a6a7a8a9" +
  "aab2b3b4b5b6b7b8b9bac2c3c4c5c6c7c8c9cad2d3d4d5d6d7d8d9dae1e2e3e4e5e6e7e8e9eaf1f2f3f4f5f6f7f8f9fa"))
_AC_C = ([0, 2, 1, 2, 4, 4, 3, 4, 7, 5, 4, 4, 0, 1, 2, 0x77], bytes.fromhex(
  "000102031104052131061241510761711322328108144291a1b1c109233352f0156272d10a162434e125f11718191a262728292a35363738" +
  "393a434445464748494a535455565758595a636465666768696a737475767778797a82838485868788898a92939495969798999aa2a3a4a5a6" +
  "a7a8a9aab2b3b4b5b6b7b8b9bac2c3c4c5c6c7c8c9cad2d3d4d5d6d7d8d9dae2e3e4e5e6e7e8e9eaf2f3f4f5f6f7f8f9fa"))


def _dht() -> bytes:
  body = b''
  for tc_th, (bits, vals) in ((0x00, _DC_L), (0x10, _AC_L), (0x01, _DC_C), (0x11, _AC_C)):
    assert sum(bits) == len(vals)
    body += bytes([tc_th]) + bytes(bits) + bytes(vals)
  return b'\xff\xc4' + struct.pack('>H', len(body) + 2) + body


DHT = _dht()


def ensure_dht(jpeg: bytes) -> bytes:
  """Many webcams leave the Huffman tables out of MJPEG frames (they're the standard ones); image viewers need them."""
  i = 2
  while i + 4 <= len(jpeg) and jpeg[i] == 0xFF:
    marker = jpeg[i + 1]
    if marker == 0xC4:
      return jpeg
    if marker == 0xDA:  # start of scan with no table seen: insert before it
      return jpeg[:i] + DHT + jpeg[i:]
    i += 2 + struct.unpack_from('>H', jpeg, i + 2)[0]
  return jpeg

# ---------------------------------------------------------------- status for the driving screen


def write_status(state: str, frames: int, last_frame_age: float | None, reconnects: int, path: str = STATUS_PATH,
                 storage: str = 'internal', video_s: float | None = None, sentry: bool = False,
                 cams: dict[str, float | None] | None = None, drops: int | None = None, full: bool = False) -> None:
  """Atomically publish the grabber's state: recording / reconnecting / done / failed, plus how fresh the video is
  and where recordings go (internal / card)."""
  data = {'state': state, 'time': time.monotonic(), 'frames': frames, 'last_frame_age': last_frame_age, 'reconnects': reconnects,
          'storage': storage, 'video_s': video_s, 'sentry': sentry}
  if cams is not None:  # several cameras: each one's last-frame age (None: no picture yet), by role
    data['cams'] = cams
  if drops is not None:  # camera dropouts this drive, across recorder restarts
    data['drops'] = drops
  if full:  # the storage is full: the oldest recordings are being deleted to make room
    data['full'] = True
  tmp = f"{path}.{os.getpid()}.tmp"
  try:
    with open(tmp, 'w') as f:
      json.dump(data, f)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
  except OSError:
    pass

# ---------------------------------------------------------------- camera


def open_device(ctx, where: tuple[int, int]):
  """A handle on the USB device at (bus, device number), or None."""
  handle = None
  for d in ctx.getDeviceIterator(skip_on_error=True):
    if handle is None and (d.getBusNumber(), d.getDeviceAddress()) == tuple(where):
      handle = d.open()
    elif hasattr(d, 'close'):  # older python-libusb1 has no close(): it's freed when collected
      d.close()
  return handle


class Camera:
  """One open session with the camera: descriptors, probe/commit, streaming transfers feeding a FrameAssembler."""
  def __init__(self, usb1, ctx, vid: int, pid: int, size, fps: int, asm: FrameAssembler, verbose: bool,
               max_packet: int | None = None, recenter: bool = True, quality: int | None = None,
               steady_fps: bool | None = None,
               where: tuple[int, int] | None = None):
    """size: (w, h), or several in order of preference: the first one the camera offers is used (self.size).
    where: (bus, device number) to open that one camera, when several of the same model are plugged in."""
    self.usb1, self.ctx, self.asm = usb1, ctx, asm
    self.max_packet = max_packet
    self.packet: int | None = None
    self.steady_fps = steady_fps  # True: hold the frame rate in the dark (AE priority 0); False: set it back (1); None: leave it
    self.steady: bool | None = None  # whether it took
    self.recenter = recenter  # a gimbal camera (OBSBOT): point it straight ahead on every open
    self.quality = quality  # MJPEG compression quality to ask for (0..10000), None: the camera's own
    self.size: tuple[int, int] | None = None
    self.handle = open_device(ctx, where) if where is not None else ctx.openByVendorIDAndProductID(vid, pid)
    if self.handle is None:
      raise LookupError(f"camera {vid:04x}:{pid:04x} not found or not accessible (run with sudo)")
    self.transfers: list = []
    self.claimed: list[int] = []
    self.running = False
    self.failed = False
    self.fail_reason = ""  # why the session failed, for the log
    self.vs_if = None
    self.iso = False
    try:
      self._setup(size, fps, verbose)
    except BaseException:
      self.close()  # release what was claimed, so the retry can open it again
      raise

  def _setup(self, size, fps: int, verbose: bool):
    usb1, asm = self.usb1, self.asm
    vc_if, fmt_index, frames, alts, bulk_ep, terminal = None, None, {}, [], None, None
    for st in self.handle.getDevice().iterSettings():
      if st.getClass() != CC_VIDEO:
        continue
      if st.getSubClass() == SC_VIDEOCONTROL:
        vc_if = st.getNumber()
        terminal = camera_terminal(b''.join(bytes(d) for d in st.getExtra()))
      elif st.getSubClass() == SC_VIDEOSTREAMING:
        if self.vs_if is None:
          self.vs_if = st.getNumber()
        if st.getNumber() != self.vs_if:
          continue
        if st.getAlternateSetting() == 0:
          fmt_index, frames = mjpeg_frames(b''.join(bytes(d) for d in st.getExtra()))  # one entry per descriptor
        for ep in st.iterEndpoints():
          kind = ep.getAttributes() & 0x3
          if kind == 1 and ep.getAddress() & 0x80:
            alts.append((st.getAlternateSetting(), ep.getAddress(), packet_bytes(ep.getMaxPacketSize())))
          elif kind == 2 and ep.getAddress() & 0x80:
            bulk_ep = ep.getAddress()
    wanted = [tuple(size)] if isinstance(size[0], int) else [tuple(s) for s in size]
    size = pick_size(wanted, frames)
    if self.vs_if is None or fmt_index is None or size is None:
      raise ValueError(f"no MJPEG {' or '.join(f'{w}x{h}' for w, h in wanted)} on this camera; MJPEG sizes: {sorted(frames)}")
    self.size = size
    if verbose:
      print(f"video control if {vc_if}, streaming if {self.vs_if}, MJPEG format {fmt_index}, {size[0]}x{size[1]} = frame {frames[size]}")
      print("isochronous alt settings (alt, endpoint, bytes/packet):", alts or "none", "| bulk endpoint:", bulk_ep)

    h = self.handle
    for intf in (vc_if, self.vs_if):
      if intf is not None:
        if h.kernelDriverActive(intf):
          h.detachKernelDriver(intf)
        h.claimInterface(intf)
        self.claimed.append(intf)
    self.vc_if, self.terminal = vc_if, terminal  # for ptz()
    if self.recenter and vc_if is not None and terminal is not None:
      self._recenter(vc_if, terminal, verbose)
    if self.steady_fps is not None and vc_if is not None and terminal is not None:
      req = steady_fps_request(terminal[0], terminal[1], vc_if, hold=self.steady_fps)
      try:
        if req is not None:
          self.handle.controlWrite(REQ_OUT, SET_CUR, req[0], req[1], req[2], TIMEOUT_MS)
        self.steady = req is not None and self.steady_fps
      except Exception as e:
        self.steady = False
        if verbose:
          print(f"hold the frame rate in the dark: refused ({e})")
      if verbose:
        print(f"hold the frame rate in the dark: {'on' if self.steady else 'off' if req else 'not offered by this camera'}")
    h.setInterfaceAltSetting(self.vs_if, 0)
    cur = h.controlRead(REQ_IN, GET_CUR, VS_PROBE << 8, self.vs_if, 48, TIMEOUT_MS)
    probe = build_probe(bytes(cur), fmt_index, frames[size], round(1e7 / fps), self.quality)
    h.controlWrite(REQ_OUT, SET_CUR, VS_PROBE << 8, self.vs_if, probe, TIMEOUT_MS)
    probe = bytes(h.controlRead(REQ_IN, GET_CUR, VS_PROBE << 8, self.vs_if, len(probe), TIMEOUT_MS))
    h.controlWrite(REQ_OUT, SET_CUR, VS_COMMIT << 8, self.vs_if, probe, TIMEOUT_MS)
    max_frame, max_payload = probe_sizes(probe)
    asm.max_frame = max(asm.max_frame, max_frame * 2)
    if verbose:
      print(f"negotiated: max frame {max_frame} B, max payload {max_payload} B per packet, quality {probe_quality(probe)}")

    if alts:
      # smallest alt setting that fits first, then the bigger ones: switching alt settings is where the USB host
      # reserves bandwidth, and it can refuse one (-ENOSPC shows up as LIBUSB_ERROR_OTHER)
      chosen, errors = None, []
      for alt, ep, pkt in alt_order(alts, max_payload, self.max_packet):
        try:
          h.setInterfaceAltSetting(self.vs_if, alt)
          chosen = (alt, ep, pkt)
          break
        except usb1.USBError as e:
          errors.append(f"alt {alt} ({pkt} B/packet): {e}")
      if chosen is None:
        raise OSError("every alt setting was refused: " + "; ".join(errors))
      alt, ep, pkt = chosen
      self.packet = pkt  # bytes per USB packet it got (for the log)
      if verbose:
        print(f"using alt setting {alt}: {pkt} B/packet")
      packets, count = iso_layout(pkt)
      for _ in range(count):
        t = h.getTransfer(iso_packets=packets)
        t.setIsochronous(ep, packets * pkt, callback=self._on_transfer, timeout=TIMEOUT_MS)
        self.transfers.append(t)
    elif bulk_ep is not None:
      for _ in range(NUM_TRANSFERS):
        t = h.getTransfer()
        t.setBulk(bulk_ep, max(max_payload, 512), callback=self._on_transfer, timeout=TIMEOUT_MS)
        self.transfers.append(t)
    else:
      raise OSError("no streaming endpoint found")
    self.iso = bool(alts)

  def _recenter(self, vc_if: int, terminal: tuple[int, int], verbose: bool) -> None:
    """Point a gimbal camera (OBSBOT) straight ahead and zoom all the way out, every time it's opened. Best effort:
    a camera that refuses still records. (AI tracking is set in OBSBOT's own app; it isn't a standard control.)"""
    tid, controls = terminal
    reqs = recenter_requests(tid, controls, vc_if)
    if controls >> CT_ZOOM_BIT & 1:
      try:  # widest view: the smallest zoom the camera takes
        lo = bytes(self.handle.controlRead(REQ_IN, GET_MIN, CT_ZOOM_ABSOLUTE << 8, (tid << 8) | vc_if, 2, TIMEOUT_MS))
        reqs.append((CT_ZOOM_ABSOLUTE << 8, (tid << 8) | vc_if, lo[:2]))
      except Exception:
        pass
    for value, index, data in reqs:
      try:
        self.handle.controlWrite(REQ_OUT, SET_CUR, value, index, data, TIMEOUT_MS)
        if verbose:
          print(f"camera control {value >> 8:#04x} set: {data.hex()}")
      except Exception as e:
        if verbose:
          print(f"camera control {value >> 8:#04x} refused: {e}")

  @property
  def can_move(self) -> bool:
    """A gimbal camera (OBSBOT): it offers pan/tilt."""
    t = getattr(self, 'terminal', None)
    return t is not None and bool(t[1] >> CT_PANTILT_BIT & 1)

  def ptz(self, action: str) -> tuple[int, int, int]:
    """One step of pan, tilt or zoom (PTZ_ACTIONS); returns the new (pan, tilt, zoom), pan and tilt in degrees."""
    if not self.can_move:
      raise OSError("this camera can't pan or tilt")
    h, (tid, controls) = self.handle, self.terminal
    index = (tid << 8) | self.vc_if
    has_zoom = bool(controls >> CT_ZOOM_BIT & 1)

    def read(req):
      pt = struct.unpack('<ii', bytes(h.controlRead(REQ_IN, req, CT_PANTILT_ABSOLUTE << 8, index, 8, TIMEOUT_MS)))
      z = struct.unpack('<H', bytes(h.controlRead(REQ_IN, req, CT_ZOOM_ABSOLUTE << 8, index, 2, TIMEOUT_MS)))[0] if has_zoom else 0
      return (*pt, z)
    cur, lo, hi = read(GET_CUR), read(GET_MIN), read(GET_MAX)
    if action.startswith('zoom') and not has_zoom:
      raise OSError("this camera can't zoom")
    pan, tilt, zoom = ptz_target(action, cur, lo, hi)
    if (pan, tilt) != cur[:2]:
      h.controlWrite(REQ_OUT, SET_CUR, CT_PANTILT_ABSOLUTE << 8, index, struct.pack('<ii', pan, tilt), TIMEOUT_MS)
    if has_zoom and zoom != cur[2]:
      h.controlWrite(REQ_OUT, SET_CUR, CT_ZOOM_ABSOLUTE << 8, index, struct.pack('<H', zoom), TIMEOUT_MS)
    return round(pan * PAN_RIGHT / 3600), round(tilt / 3600), zoom

  def point(self, pan_deg: float | None = None, tilt_deg: float | None = None) -> int:
    """Turn a gimbal camera to `pan_deg` (+ right, - left; 0 ahead) and/or tilt it to `tilt_deg` (+ up), keeping
    whatever isn't given (and the zoom); returns the pan it took, or the tilt if only tilting (degrees, within range)."""
    if not self.can_move:
      raise OSError("this camera can't pan or tilt")
    h, (tid, _controls) = self.handle, self.terminal
    index = (tid << 8) | self.vc_if

    def read(req):
      return struct.unpack('<ii', bytes(h.controlRead(REQ_IN, req, CT_PANTILT_ABSOLUTE << 8, index, 8, TIMEOUT_MS)))
    (pan, tilt), lo, hi = read(GET_CUR), read(GET_MIN), read(GET_MAX)
    if pan_deg is not None:
      pan = min(max(round(pan_deg * 3600 * PAN_RIGHT), lo[0]), hi[0])
    if tilt_deg is not None:
      tilt = min(max(round(tilt_deg * 3600), lo[1]), hi[1])
    h.controlWrite(REQ_OUT, SET_CUR, CT_PANTILT_ABSOLUTE << 8, index, struct.pack('<ii', pan, tilt), TIMEOUT_MS)
    return round((pan * PAN_RIGHT if pan_deg is not None or tilt_deg is None else tilt) / 3600)

  def _on_transfer(self, t):
    usb1 = self.usb1
    st = t.getStatus()
    if st == usb1.TRANSFER_COMPLETED:
      if self.iso:
        for status, buf in t.iterISO():
          if status == usb1.TRANSFER_COMPLETED and buf:
            self.asm.feed(bytes(buf))
      else:
        self.asm.feed(bytes(t.getBuffer()[:t.getActualLength()]))
    elif st in (usb1.TRANSFER_NO_DEVICE, usb1.TRANSFER_ERROR):
      self.failed = True  # camera dropped off the bus: the main loop reopens it
      self.fail_reason = self.fail_reason or ("transfer: no device" if st == usb1.TRANSFER_NO_DEVICE else "transfer error")
      return
    if self.running:
      try:
        t.submit()
      except self.usb1.USBError as e:
        self.failed = True
        self.fail_reason = self.fail_reason or f"resubmit: {e}"

  def start(self):
    self.running = True
    try:
      for t in self.transfers:
        t.submit()
    except self.usb1.USBError as e:
      # e.g. the host has no isochronous bandwidth left for it: fail this session, the caller reopens later
      self.failed = True
      self.fail_reason = f"submit: {e}"

  def close(self):
    self.running = False
    for t in self.transfers:
      try:
        t.cancel()
      except self.usb1.USBError:
        pass
    deadline = time.monotonic() + 1.0
    while any(t.isSubmitted() for t in self.transfers) and time.monotonic() < deadline:
      try:
        self.ctx.handleEventsTimeout(tv=0.05)
      except self.usb1.USBError:
        break
    try:
      if self.vs_if is not None:  # alt 0 hands the isochronous bandwidth back to the host
        self.handle.setInterfaceAltSetting(self.vs_if, 0)
      for intf in self.claimed:
        self.handle.releaseInterface(intf)
    except self.usb1.USBError:
      pass
    try:
      self.handle.close()
    except self.usb1.USBError:
      pass

  def reset(self):
    """USB-reset the camera: it re-enumerates with nothing reserved, for when sessions keep failing."""
    try:
      self.handle.resetDevice()
    except self.usb1.USBError:
      pass


def main():
  import usb1

  ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  ap.add_argument('--vid-pid', default='auto', help='vendor:product of the camera (default: the first webcam plugged in)')
  ap.add_argument('--size', default='640x480')
  ap.add_argument('--fps', type=int, default=10)
  ap.add_argument('--seconds', type=float, default=10.0)
  ap.add_argument('--quality', type=int, default=None,
                  help='ask for this MJPEG compression quality, 0..10000 (10000 = least compression); default: the camera\'s own')
  ap.add_argument('--steady-fps', action='store_true', help='hold the frame rate in the dark (a darker picture)')
  ap.add_argument('--force', action='store_true', help="run even while the recorder (blindspotd) has the camera")
  ap.add_argument('--max-packet', type=int, default=0,
                  help=f'largest USB packet to use, bytes (default: what the camera asks for, and {SAFE_PACKET} on every ' +
                       'other try if it keeps dropping off)')
  ap.add_argument('--save', type=int, default=3, help='frames to save, spread over the run')
  ap.add_argument('--out', default='/data/media/0/blindspot')
  ap.add_argument('--record', type=float, default=0.0, help='also save frames at this rate (fps) for the whole run, ' +
                  'for testing a detector offline, e.g. --record 2 --seconds 300')
  args = ap.parse_args()
  if recorder_running() and not args.force:
    sys.exit("the recorder (blindspotd) is using the camera (car on, or sentry mode): turn the car off and sentry mode " +
             "off first, or test its recordings instead (--force runs anyway, and both lose the camera)")
  if args.vid_pid == 'auto':
    found = find_uvc_camera()
    if found is None:
      sys.exit("no USB webcam found (lsusb lists what's plugged in)")
    vid, pid = found
    print(f"camera {vid:04x}:{pid:04x}")
  else:
    vid, pid = (int(x, 16) for x in args.vid_pid.split(':'))
  size = tuple(int(x) for x in args.size.lower().split('x'))

  os.makedirs(args.out, exist_ok=True)
  rec_dir = os.path.join(args.out, time.strftime('rec_%Y%m%d_%H%M%S')) if args.record > 0 else None
  if rec_dir:
    os.makedirs(rec_dir)

  ctx = usb1.USBContext()
  asm = FrameAssembler()
  cam, reconnects, down_since, down_total, last_err = None, 0, None, 0.0, ""
  quick_drops, opened_t = 0, 0.0  # sessions in a row that died right away: every other try uses SAFE_PACKET
  saved, next_save, recorded, next_rec, seen, sizes = [], 0.5, 0, 0.0, 0, []
  r0, t0 = resource.getrusage(resource.RUSAGE_SELF), time.monotonic()
  total_frames, last_frame_t, next_status, outcome = 0, None, 0.0, 'failed'
  write_status('recording', 0, None, 0, path=TOOL_STATUS_PATH)
  try:
    while time.monotonic() - t0 < args.seconds:
      el = time.monotonic() - t0
      if el >= next_status:
        now = time.monotonic()
        write_status('reconnecting' if cam is None else 'recording', total_frames,
                     None if last_frame_t is None else now - last_frame_t, reconnects, path=TOOL_STATUS_PATH)
        next_status = el + STATUS_EVERY
      if cam is None:
        try:
          cam = Camera(usb1, ctx, vid, pid, size, args.fps, asm, verbose=(reconnects == 0 and down_since is None),
                       max_packet=args.max_packet or packet_cap(quick_drops), quality=args.quality,
                       steady_fps=True if args.steady_fps else None)
          cam.start()
          opened_t = time.monotonic()
          if down_since is not None:
            down_total += time.monotonic() - down_since
            reconnects += 1
            print(f"  {el:6.1f} s: camera back ({reconnects} reconnects so far)")
            down_since = None
        except (usb1.USBError, LookupError, OSError) as e:
          cam = None
          if down_since is None:
            down_since = time.monotonic()
            print(f"  {el:6.1f} s: camera not available ({e}), retrying")
          last_err = str(e)
          time.sleep(0.5)
          continue
        except ValueError as e:
          sys.exit(str(e))
      try:
        ctx.handleEventsTimeout(tv=0.1)
      except usb1.USBError:
        cam.failed = True
      if cam.failed:
        quick_drops = quick_drops + 1 if time.monotonic() - opened_t < 10.0 else 0
        print(f"  {el:6.1f} s: camera dropped off the bus, reopening")
        cam.close()
        cam, down_since = None, time.monotonic()
        asm.buf, asm.fid = bytearray(), None
        continue

      if len(asm.frames) > seen:
        total_frames += len(asm.frames) - seen
        last_frame_t = time.monotonic()
      if rec_dir and len(asm.frames) > seen and el >= next_rec:
        with open(os.path.join(rec_dir, f"{recorded:05d}_{el:08.2f}.jpg"), 'wb') as f:
          f.write(ensure_dht(asm.frames[-1]))
        recorded += 1
        next_rec = el + 1.0 / args.record
      if asm.frames and len(saved) < args.save and el >= next_save:
        path = os.path.join(args.out, f"frame_{len(saved)}.jpg")
        with open(path, 'wb') as f:
          f.write(ensure_dht(asm.frames[-1]))
        saved.append(path)
        next_save = el + args.seconds / max(args.save, 1)
      if len(asm.frames) > 200:  # keep memory flat on long runs; only the sizes matter afterwards
        sizes += [len(f) for f in asm.frames[:-1]]
        asm.frames = asm.frames[-1:]
      seen = len(asm.frames)
    outcome = 'done'
  except KeyboardInterrupt:
    print("stopped")
    outcome = 'done'
  finally:
    if cam is not None:
      cam.close()
    write_status(outcome, total_frames, None, reconnects, path=TOOL_STATUS_PATH)

  el = time.monotonic() - t0
  if down_since is not None:
    down_total += time.monotonic() - down_since
  r1 = resource.getrusage(resource.RUSAGE_SELF)
  cpu = (r1.ru_utime - r0.ru_utime) + (r1.ru_stime - r0.ru_stime)
  sizes = sorted(sizes + [len(f) for f in asm.frames])
  n = len(sizes)
  print(f"\n{n} frames in {el:.1f} s = {n / el:.1f} fps (asked {args.fps}), {asm.dropped} dropped")
  print(f"camera reconnects: {reconnects}, time without camera: {down_total:.1f} s" + (f" (last error: {last_err})" if last_err else ""))
  if sizes:
    print(f"frame size: median {sizes[n // 2] / 1024:.0f} kB, max {sizes[-1] / 1024:.0f} kB, " +
          f"{sum(sizes) / el / 1024:.0f} kB/s over USB")
  print(f"CPU: {100 * cpu / el:.1f}% of one core")
  for path in saved:
    print("saved", path)
  if rec_dir:
    print(f"recorded {recorded} frames to {rec_dir}")


if __name__ == '__main__':
  main()
