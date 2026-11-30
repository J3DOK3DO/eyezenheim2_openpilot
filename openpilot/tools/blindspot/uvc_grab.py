#!/usr/bin/env python3
"""Stage 1 of the blind-spot camera project: grab MJPEG frames from a USB (UVC) webcam without a kernel driver.

AGNOS has no uvcvideo driver (CONFIG_MEDIA_USB_SUPPORT is off), so this talks UVC to the camera directly over
libusb, which openpilot already ships for the panda. It only reads from the camera; nothing else on the device
is touched.

  sudo chmod 666 /dev/bus/usb/<bus>/<device>   # the camera's node, from lsusb (Bus 003 Device 007 -> /dev/bus/usb/003/007)
  cd /data/openpilot && python3 -m openpilot.tools.blindspot.uvc_grab --seconds 10

Saves a few frames to /data/media/0/blindspot/ and prints the frame rate, frame sizes and CPU use.
"""
import argparse
import os
import resource
import struct
import sys
import time

DEFAULT_VID_PID = (0x0c45, 0x636b)  # Sonix USB 2.0 Camera
CC_VIDEO, SC_VIDEOCONTROL, SC_VIDEOSTREAMING = 0x0e, 0x01, 0x02
SET_CUR, GET_CUR = 0x01, 0x81
VS_PROBE, VS_COMMIT = 0x01, 0x02
REQ_OUT, REQ_IN = 0x21, 0xA1  # class request to an interface
VS_FORMAT_MJPEG, VS_FRAME_MJPEG = 0x06, 0x07
CS_INTERFACE = 0x24
ISO_PACKETS = 128  # packets per isochronous transfer: 16 ms of microframes, ~60 Python callbacks a second
NUM_TRANSFERS = 6
TIMEOUT_MS = 1000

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


def packet_bytes(w_max_packet_size: int) -> int:
  """Bytes per (micro)frame of a high-speed isochronous endpoint: size bits 0-10 times (1 + extra transactions, bits 11-12)."""
  return (w_max_packet_size & 0x7FF) * (1 + ((w_max_packet_size >> 11) & 0x3))


def choose_alt(alts: list[tuple[int, int, int]], need: int) -> tuple[int, int, int] | None:
  """(alt setting, endpoint, bytes per packet) with the smallest bandwidth that still carries `need` bytes per packet."""
  ok = [a for a in alts if a[2] >= need]
  return min(ok, key=lambda a: a[2]) if ok else (max(alts, key=lambda a: a[2]) if alts else None)

# ---------------------------------------------------------------- probe / commit


PROBE = struct.Struct('<HBBIHHHHHII')  # UVC 1.0 fields (26 bytes); 1.1+ appends more, which we pass through untouched


def build_probe(base: bytes, fmt: int, frame: int, interval_100ns: int) -> bytes:
  f = list(PROBE.unpack_from(base.ljust(PROBE.size, b'\0')))
  f[0], f[1], f[2], f[3] = 1, fmt, frame, interval_100ns  # bmHint: keep the frame interval
  return PROBE.pack(*f) + base[PROBE.size:]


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

# ---------------------------------------------------------------- camera


def main():
  import usb1

  ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  ap.add_argument('--vid-pid', default=f'{DEFAULT_VID_PID[0]:04x}:{DEFAULT_VID_PID[1]:04x}')
  ap.add_argument('--size', default='640x480')
  ap.add_argument('--fps', type=int, default=10)
  ap.add_argument('--seconds', type=float, default=10.0)
  ap.add_argument('--save', type=int, default=3, help='frames to save, spread over the run')
  ap.add_argument('--out', default='/data/media/0/blindspot')
  ap.add_argument('--record', type=float, default=0.0, help='also save frames at this rate (fps) for the whole run, ' +
                  'for testing a detector offline, e.g. --record 2 --seconds 300')
  args = ap.parse_args()
  vid, pid = (int(x, 16) for x in args.vid_pid.split(':'))
  want = tuple(int(x) for x in args.size.lower().split('x'))

  ctx = usb1.USBContext()
  handle = ctx.openByVendorIDAndProductID(vid, pid)
  if handle is None:
    sys.exit(f"camera {args.vid_pid} not found or not accessible: is it plugged in, and did you chmod its /dev/bus/usb node?")
  dev = handle.getDevice()

  vc_if = vs_if = None
  fmt_index, frames, alts, bulk_ep = None, {}, [], None
  for s in dev.iterSettings():
    if s.getClass() != CC_VIDEO:
      continue
    if s.getSubClass() == SC_VIDEOCONTROL:
      vc_if = s.getNumber()
    elif s.getSubClass() == SC_VIDEOSTREAMING:
      if vs_if is None:
        vs_if = s.getNumber()
      if s.getNumber() != vs_if:
        continue
      if s.getAlternateSetting() == 0:
        fmt_index, frames = mjpeg_frames(b''.join(bytes(d) for d in s.getExtra()))  # one entry per descriptor
      for ep in s.iterEndpoints():
        kind = ep.getAttributes() & 0x3
        if kind == 1 and ep.getAddress() & 0x80:
          alts.append((s.getAlternateSetting(), ep.getAddress(), packet_bytes(ep.getMaxPacketSize())))
        elif kind == 2 and ep.getAddress() & 0x80:
          bulk_ep = ep.getAddress()
  if vs_if is None or fmt_index is None or want not in frames:
    sys.exit(f"no MJPEG {args.size} on this camera; MJPEG sizes: {sorted(frames)}")
  print(f"video control if {vc_if}, streaming if {vs_if}, MJPEG format {fmt_index}, {args.size} = frame {frames[want]}")
  print("isochronous alt settings (alt, endpoint, bytes/packet):", alts or "none", "| bulk endpoint:", bulk_ep)

  for intf in (vc_if, vs_if):
    if intf is not None:
      if handle.kernelDriverActive(intf):
        handle.detachKernelDriver(intf)
      handle.claimInterface(intf)
  handle.setInterfaceAltSetting(vs_if, 0)

  cur = handle.controlRead(REQ_IN, GET_CUR, VS_PROBE << 8, vs_if, 48, TIMEOUT_MS)
  probe = build_probe(bytes(cur), fmt_index, frames[want], round(1e7 / args.fps))
  handle.controlWrite(REQ_OUT, SET_CUR, VS_PROBE << 8, vs_if, probe, TIMEOUT_MS)
  probe = bytes(handle.controlRead(REQ_IN, GET_CUR, VS_PROBE << 8, vs_if, len(probe), TIMEOUT_MS))
  handle.controlWrite(REQ_OUT, SET_CUR, VS_COMMIT << 8, vs_if, probe, TIMEOUT_MS)
  max_frame, max_payload = probe_sizes(probe)
  print(f"negotiated: max frame {max_frame} B, max payload {max_payload} B per packet")

  asm = FrameAssembler(max(max_frame, 64 * 1024) * 2)
  transfers = []

  def on_transfer(t):
    if t.getStatus() == usb1.TRANSFER_COMPLETED:
      if alts:
        for status, buf in t.iterISO():
          if status == usb1.TRANSFER_COMPLETED and buf:
            asm.feed(bytes(buf))
      else:
        asm.feed(bytes(t.getBuffer()[:t.getActualLength()]))
    if running:
      t.submit()

  running = True
  if alts:
    # smallest alt setting that fits first, then the bigger ones: switching alt settings is where the USB host
    # reserves bandwidth, and it can refuse one (-ENOSPC shows up as LIBUSB_ERROR_OTHER)
    first = choose_alt(alts, max_payload)
    order = sorted(alts, key=lambda a: (a[2] < first[2], a[2]))
    chosen, errors = None, []
    for alt, ep, pkt in order:
      try:
        handle.setInterfaceAltSetting(vs_if, alt)
        chosen = (alt, ep, pkt)
        break
      except usb1.USBError as e:
        errors.append(f"alt {alt} ({pkt} B/packet): {e}")
    if chosen is None:
      print("every alt setting was refused:\n  " + "\n  ".join(errors))
      print("\nlast kernel messages:")
      os.system("sudo -n dmesg 2>/dev/null | tail -n 25 || dmesg | tail -n 25")
      sys.exit(1)
    for e in errors:
      print("refused:", e)
    alt, ep, pkt = chosen
    print(f"using alt setting {alt}: {pkt} B/packet")
    for _ in range(NUM_TRANSFERS):
      t = handle.getTransfer(iso_packets=ISO_PACKETS)
      t.setIsochronous(ep, ISO_PACKETS * pkt, callback=on_transfer, timeout=TIMEOUT_MS)
      transfers.append(t)
  elif bulk_ep is not None:
    for _ in range(NUM_TRANSFERS):
      t = handle.getTransfer()
      t.setBulk(bulk_ep, max(max_payload, 512), callback=on_transfer, timeout=TIMEOUT_MS)
      transfers.append(t)
  else:
    sys.exit("no streaming endpoint found")

  os.makedirs(args.out, exist_ok=True)
  r0, t0 = resource.getrusage(resource.RUSAGE_SELF), time.monotonic()
  for t in transfers:
    t.submit()
  saved, next_save = [], 0.5
  rec_dir = os.path.join(args.out, time.strftime('rec_%Y%m%d_%H%M%S')) if args.record > 0 else None
  if rec_dir:
    os.makedirs(rec_dir)
  recorded, next_rec, seen = 0, 0.0, 0
  try:
    while time.monotonic() - t0 < args.seconds:
      ctx.handleEventsTimeout(tv=0.1)
      el = time.monotonic() - t0
      if rec_dir and len(asm.frames) > seen and el >= next_rec:
        with open(os.path.join(rec_dir, f"{recorded:05d}_{el:08.2f}.jpg"), 'wb') as f:
          f.write(ensure_dht(asm.frames[-1]))
        recorded += 1
        next_rec = el + 1.0 / args.record
      seen = len(asm.frames)
      if len(asm.frames) > 200:  # keep memory flat on long runs; only the count and sizes matter afterwards
        asm.sizes = getattr(asm, 'sizes', []) + [len(f) for f in asm.frames[:-1]]
        asm.frames = asm.frames[-1:]
        seen = 1
      if asm.frames and len(saved) < args.save and el >= next_save:
        path = os.path.join(args.out, f"frame_{len(saved)}.jpg")
        with open(path, 'wb') as f:
          f.write(ensure_dht(asm.frames[-1]))
        saved.append(path)
        next_save = el + args.seconds / max(args.save, 1)
  finally:
    running = False
    for t in transfers:
      try:
        t.cancel()
      except usb1.USBError:
        pass
    deadline = time.monotonic() + 1.0
    while any(t.isSubmitted() for t in transfers) and time.monotonic() < deadline:
      ctx.handleEventsTimeout(tv=0.05)
    handle.setInterfaceAltSetting(vs_if, 0)
    for intf in (vc_if, vs_if):
      if intf is not None:
        handle.releaseInterface(intf)

  el = time.monotonic() - t0
  r1 = resource.getrusage(resource.RUSAGE_SELF)
  cpu = (r1.ru_utime - r0.ru_utime) + (r1.ru_stime - r0.ru_stime)
  sizes = sorted(getattr(asm, 'sizes', []) + [len(f) for f in asm.frames])
  n = len(sizes)
  print(f"\n{n} frames in {el:.1f} s = {n / el:.1f} fps (asked {args.fps}), {asm.dropped} dropped")
  if sizes:
    print(f"frame size: median {sizes[len(sizes) // 2] / 1024:.0f} kB, max {sizes[-1] / 1024:.0f} kB, " +
          f"{sum(sizes) / el / 1024:.0f} kB/s over USB")
  print(f"CPU: {100 * cpu / el:.1f}% of one core")
  for p in saved:
    print("saved", p)
  if rec_dir:
    print(f"recorded {recorded} frames to {rec_dir}")


if __name__ == '__main__':
  main()
