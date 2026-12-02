import io
import struct

from PIL import Image

from openpilot.tools.blindspot.uvc_grab import (DHT, FrameAssembler, build_probe, choose_alt, ensure_dht, mjpeg_frames,
                                                packet_bytes, probe_sizes)


def jpeg(color=(200, 40, 40)) -> bytes:
  b = io.BytesIO()
  Image.new('RGB', (64, 48), color).save(b, 'JPEG', quality=90)
  return b.getvalue()


def strip_dht(j: bytes) -> bytes:
  out, i = j[:2], 2
  while j[i + 1] != 0xDA:
    n = 2 + struct.unpack_from('>H', j, i + 2)[0]
    if j[i + 1] != 0xC4:
      out += j[i:i + n]
    i += n
  return out + j[i:]


def test_dht_matches_the_standard_tables():
  # PIL's (non-optimized) encoder uses the standard tables: stripped and re-added, the image decodes the same
  j = jpeg()
  bare = strip_dht(j)
  assert b'\xff\xc4' not in bare[:bare.index(b'\xff\xda')]
  fixed = ensure_dht(bare)
  assert Image.open(io.BytesIO(fixed)).convert('RGB').tobytes() == Image.open(io.BytesIO(j)).convert('RGB').tobytes()
  assert ensure_dht(j) == j  # already has tables: untouched
  assert DHT[:2] == b'\xff\xc4'


def payload(data: bytes, fid: int, eof: bool = False, err: bool = False) -> bytes:
  return bytes([2, fid | (2 if eof else 0) | (0x40 if err else 0)]) + data


def test_frames_join_on_eof_and_fid_flip():
  a, b = jpeg((10, 200, 10)), jpeg((10, 10, 200))
  asm = FrameAssembler()
  for i in range(0, len(a), 100):  # frame 1 ends with EOF
    asm.feed(payload(a[i:i + 100], 0, eof=i + 100 >= len(a)))
  for i in range(0, len(b), 100):  # frame 2 has no EOF: the FID flip of the next payload ends it
    asm.feed(payload(b[i:i + 100], 1))
  asm.feed(payload(b'', 0))
  assert asm.frames == [a, b]


def test_error_frames_and_junk_dropped():
  a = jpeg()
  asm = FrameAssembler()
  asm.feed(payload(a[:50], 0))
  asm.feed(payload(a[50:], 0, eof=True, err=True))
  asm.feed(payload(b'not a jpeg', 1, eof=True))
  asm.feed(b'\x01')  # too short
  assert asm.frames == [] and asm.dropped == 2


def test_descriptors_and_bandwidth():
  fmt = bytes([11, 0x24, 0x06, 1, 2, 0, 1, 0, 0, 0, 0])
  f1 = bytes([30, 0x24, 0x07, 1, 0]) + struct.pack('<HH', 1920, 1080) + bytes(21)
  f4 = bytes([30, 0x24, 0x07, 4, 0]) + struct.pack('<HH', 640, 480) + bytes(21)
  unc = bytes([27, 0x24, 0x04, 2]) + bytes(23)
  uf = bytes([30, 0x24, 0x05, 1, 0]) + struct.pack('<HH', 320, 240) + bytes(21)
  idx, frames = mjpeg_frames(fmt + f1 + f4 + unc + uf)
  assert idx == 1 and frames == {(1920, 1080): 1, (640, 480): 4}  # the uncompressed 320x240 isn't MJPEG
  assert packet_bytes(0x1400) == 1024 * 3 and packet_bytes(0x0080) == 128
  alts = [(1, 0x81, 128), (2, 0x81, 512), (3, 0x81, 1024), (7, 0x81, 3072)]
  assert choose_alt(alts, 400)[0] == 2
  assert choose_alt(alts, 5000)[0] == 7  # nothing big enough: the biggest


def test_probe_round_trip():
  base = bytes(34)
  p = build_probe(base, 1, 4, 1_000_000)
  assert len(p) == 34 and p[2] == 1 and p[3] == 4 and struct.unpack_from('<I', p, 4)[0] == 1_000_000
  q = bytearray(p)
  struct.pack_into('<II', q, 18, 614400, 3072)
  assert probe_sizes(bytes(q)) == (614400, 3072)


def test_biggest_wanted_size_the_camera_offers():
  from openpilot.tools.blindspot.uvc_grab import pick_size
  wanted = [(1920, 1080), (1280, 720), (640, 480)]
  assert pick_size(wanted, {(640, 480): 1, (1280, 720): 3, (1920, 1080): 4}) == (1920, 1080)
  assert pick_size(wanted, {(640, 480): 1, (1280, 720): 3}) == (1280, 720)
  assert pick_size(wanted, {(640, 480): 1, (320, 240): 2}) == (640, 480)
  assert pick_size(wanted, {(320, 240): 2}) is None
