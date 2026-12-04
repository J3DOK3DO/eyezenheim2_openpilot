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
  assert choose_alt(alts, 5000, max_packet=1024)[0] == 3  # the fallback: the biggest single-transaction one
  assert choose_alt([(6, 0x81, 3072)], 400, max_packet=1024)[0] == 6  # only high-bandwidth ones: use them


def test_what_the_camera_asks_for_then_single_transaction_packets():
  from openpilot.tools.blindspot.uvc_grab import SAFE_PACKET, alt_order, packet_cap
  alts = [(1, 129, 128), (2, 129, 256), (3, 129, 800), (4, 129, 1600), (5, 129, 2400), (6, 129, 3072)]
  # an OBSBOT asks for 3072 B/packet at 1080p and streams fine on it: first try is what the camera asks for
  assert [a[0] for a in alt_order(alts, 3072)][0] == 6
  # an old Sonix asked for 1600 at 720p 30 fps and dropped off the bus on it every time: the fallback stays at 800
  assert [a[0] for a in alt_order(alts, 1600, SAFE_PACKET)] == [3, 2, 1, 4, 5, 6]
  assert [a[0] for a in alt_order(alts, 200, SAFE_PACKET)] == [2, 3, 1, 4, 5, 6]
  assert [packet_cap(n) for n in range(4)] == [None, SAFE_PACKET, None, SAFE_PACKET]


def test_finds_the_webcam_by_its_video_interface(tmp_path):
  from openpilot.tools.blindspot.uvc_grab import find_uvc_camera

  def dev(name, vid, pid, classes):
    d = tmp_path / name
    d.mkdir()
    (d / 'idVendor').write_text(vid + '\n')
    (d / 'idProduct').write_text(pid + '\n')
    for i, c in enumerate(classes):
      (tmp_path / f'{name}:1.{i}').mkdir()
      (tmp_path / f'{name}:1.{i}' / 'bInterfaceClass').write_text(c + '\n')
  dev('3-1', '0bda', '9210', ['08'])  # the card reader
  dev('3-2', '3564', 'fef0', ['0e', '0e', '01', '01'])  # OBSBOT Tiny: video + audio
  assert find_uvc_camera(tmp_path) == (0x3564, 0xfef0)
  assert find_uvc_camera(tmp_path / 'nothing') is None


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


def test_gimbal_camera_is_pointed_straight_ahead():
  from openpilot.tools.blindspot.uvc_grab import camera_terminal, recenter_requests
  header = bytes([13, 0x24, 0x01, 0x00, 0x01]) + bytes(8)  # VC header
  # camera terminal id 1, type 0x0201, 3 bytes of bmControls with pan/tilt (bit 11) and zoom (bit 9) absolute
  cam = bytes([18, 0x24, 0x02, 1]) + struct.pack('<H', 0x0201) + bytes([0, 0]) + bytes(6) + bytes([3]) + \
        (1 << 11 | 1 << 9 | 1 << 1).to_bytes(3, 'little')
  out = bytes([9, 0x24, 0x03, 3]) + struct.pack('<H', 0x0101) + bytes([0, 2, 0])
  tid, controls = camera_terminal(header + cam + out)
  assert tid == 1 and controls >> 11 & 1
  assert recenter_requests(tid, controls, 0) == [(0x0D << 8, (1 << 8) | 0, bytes(8))]  # pan 0, tilt 0
  assert recenter_requests(tid, 1 << 1, 0) == []  # no gimbal (the old Sonix): nothing sent
  assert camera_terminal(header + out) is None


def test_knows_when_the_recorder_has_the_camera(tmp_path):
  from openpilot.tools.blindspot.uvc_grab import recorder_running
  (tmp_path / '1').mkdir()
  (tmp_path / '1' / 'cmdline').write_bytes(b'python\0-m\0openpilot.selfdrive.ui.ui\0')
  assert not recorder_running(tmp_path)
  (tmp_path / '8625').mkdir()
  (tmp_path / '8625' / 'cmdline').write_bytes(b'openpilot.selfdrive.blindspot.blindspotd\0')
  assert recorder_running(tmp_path)


def test_asking_for_compression_quality():
  from openpilot.tools.blindspot.uvc_grab import PROBE, build_probe, probe_quality
  base = bytes(PROBE.size)
  assert probe_quality(build_probe(base, 1, 4, 333333)) == 0 and build_probe(base, 1, 4, 333333)[0] == 1
  p = build_probe(base, 1, 4, 333333, quality=10000)
  assert probe_quality(p) == 10000 and p[0] == 1 | 0x08  # bmHint: frame interval and quality
  assert probe_quality(build_probe(base, 1, 4, 333333, quality=99999)) == 10000


def test_finds_every_webcam_with_its_port(tmp_path):
  from openpilot.tools.blindspot.uvc_grab import find_uvc_cameras

  def dev(name, vid, pid, classes, bus, devnum):
    d = tmp_path / name
    d.mkdir()
    for k, v in (('idVendor', vid), ('idProduct', pid), ('busnum', str(bus)), ('devnum', str(devnum))):
      (d / k).write_text(v + '\n')
    for i, c in enumerate(classes):
      (tmp_path / f'{name}:1.{i}').mkdir()
      (tmp_path / f'{name}:1.{i}' / 'bInterfaceClass').write_text(c + '\n')
  dev('3-1.1', '0bda', '9210', ['08'], 3, 4)  # the card reader
  dev('3-1.2', '1bcf', '2284', ['0e', '0e'], 3, 5)  # two cameras, the same model
  dev('3-1.3', '1bcf', '2284', ['0e', '0e'], 3, 7)
  got = find_uvc_cameras(tmp_path)
  assert [(c['port'], c['bus'], c['dev']) for c in got] == [('3-1.2', 3, 5), ('3-1.3', 3, 7)]
  assert find_uvc_cameras(tmp_path / 'nothing') == []


def test_hold_the_frame_rate_in_the_dark():
  from openpilot.tools.blindspot.uvc_grab import steady_fps_request
  assert steady_fps_request(1, 1 << 2 | 1 << 11, 0) == (0x03 << 8, (1 << 8) | 0, bytes([0]))  # AE priority off
  assert steady_fps_request(1, 1 << 2, 0, hold=False)[2] == bytes([1])  # set back: the frame rate may drop again
  assert steady_fps_request(1, 1 << 11, 0) is None  # a camera without the control: nothing sent


def test_isochronous_transfers_stay_small_enough_for_fragmented_memory():
  from openpilot.tools.blindspot import uvc_grab as g
  for pkt in (1024, 2048, 3072, 3 * 1024, 512, 192):
    packets, count = g.iso_layout(pkt)
    assert packets * pkt <= max(g.ISO_TRANSFER_BYTES, g.ISO_MIN_PACKETS * pkt)  # 32 KB: "order 3" or less
    assert packets * count >= g.ISO_QUEUE_PACKETS  # still ~256 ms queued
  assert g.iso_layout(1024) == (32, 64)  # these cameras: 1 KB packets, was 128 KB per transfer
