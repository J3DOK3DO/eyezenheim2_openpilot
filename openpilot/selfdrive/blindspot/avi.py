"""Minimal MJPEG AVI writer: the webcam's JPEG frames go into the file as they are, with no re-encoding, so recording
video costs about as little CPU as saving files. Plays in VLC (Windows, Mac, phones), the Windows Media Player /
Films & TV apps, and anything built on ffmpeg. QuickTime on a Mac doesn't open AVI: use VLC or IINA there.

Layout: RIFF 'AVI ' [ LIST hdrl [avih, LIST strl [strh, strf]] ] [ LIST movi [00dc ...] ] [idx1]
The frame counts and sizes are patched in, and the index written, by close(). A file cut off by a power loss has no
index; VLC offers to repair it on open, and ffmpeg plays it as is.

Frame rate: the webcam doesn't deliver exactly what it's asked for (10 fps asked, ~9.3 delivered), and a file that
says 10 plays 7 % fast, so 8 minutes in is really 8:49 of driving. With measure=True the writer times the frames it
gets and close() writes the real rate (as rate/scale = fps x 1000 / 1000, so it can be 9.3). set_fps() sets it
outright: joining uses that to carry the measured rate over.
"""
import os
import struct
import time
from collections.abc import Iterator
from pathlib import Path
from typing import BinaryIO

AVIF_HASINDEX = 0x10
AVIIF_KEYFRAME = 0x10
RATE_SCALE = 1000  # strh frame rate = rate / scale: 9.3 fps is rate 9300


class MjpegAviWriter:
  def __init__(self, path, width: int, height: int, fps: float, measure: bool = False):
    self.width, self.height, self.fps = width, height, float(fps)
    self.measure = measure
    self._first_t: float | None = None
    self._last_t: float | None = None
    self._fps_set: float | None = None
    self.frames = 0
    self.max_frame = 0
    self._index: list[tuple[int, int]] = []  # (offset from the 'movi' fourcc, size)
    self.f: BinaryIO = open(path, 'wb')
    self._write_headers()

  def _write_headers(self) -> None:
    w, h, fps = self.width, self.height, self.fps
    avih = struct.pack('<14I', round(1_000_000 / fps), 0, 0, AVIF_HASINDEX, 0, 0, 1, 0, w, h, 0, 0, 0, 0)
    strh = b'vidsMJPG' + struct.pack('<IHHIIIIIIIIhhhh', 0, 0, 0, 0, RATE_SCALE, round(fps * RATE_SCALE), 0, 0, 0,
                                     0xFFFFFFFF, 0, 0, 0, w, h)
    strf = struct.pack('<IiiHH4sIiiII', 40, w, h, 1, 24, b'MJPG', w * h * 3, 0, 0, 0, 0)
    strl = b'strl' + self._chunk(b'strh', strh) + self._chunk(b'strf', strf)
    hdrl = b'hdrl' + self._chunk(b'avih', avih) + self._chunk(b'LIST', strl)
    f = self.f
    f.write(b'RIFF' + b'\0\0\0\0' + b'AVI ')
    f.write(b'LIST' + struct.pack('<I', len(hdrl)) + hdrl)
    # where the patched fields live: avih total frames is the 5th field, strh length the 9th after the fourccs
    self._avih_usec_pos = 12 + 8 + 4 + 8
    self._avih_frames_pos = 12 + 8 + 4 + 8 + 16
    self._avih_bufsize_pos = 12 + 8 + 4 + 8 + 28
    strh_data_pos = 12 + 8 + 4 + (8 + len(avih)) + 8 + 4 + 8
    self._strh_rate_pos = strh_data_pos + 8 + 16
    self._strh_length_pos = strh_data_pos + 8 + 24
    self._strh_bufsize_pos = strh_data_pos + 8 + 28
    self._movi_list_pos = f.tell()
    f.write(b'LIST' + b'\0\0\0\0' + b'movi')
    self._movi_fourcc_pos = self._movi_list_pos + 8

  @staticmethod
  def _chunk(fourcc: bytes, data: bytes) -> bytes:
    pad = b'\0' if len(data) % 2 else b''
    return fourcc + struct.pack('<I', len(data)) + data + pad

  def write(self, jpeg: bytes) -> None:
    self._index.append((self.f.tell() - self._movi_fourcc_pos, len(jpeg)))
    self.f.write(self._chunk(b'00dc', jpeg))
    self.frames += 1
    self.max_frame = max(self.max_frame, len(jpeg))
    if self.measure:
      now = time.monotonic()
      self._first_t = now if self._first_t is None else self._first_t
      self._last_t = now

  def set_fps(self, fps: float) -> None:
    """The rate to write on close(), instead of the one given or measured."""
    self._fps_set = fps

  def actual_fps(self) -> float:
    """What close() will write: set_fps(), else measured (at least 10 frames over 2 s), else the one given."""
    if self._fps_set:
      return self._fps_set
    if self.measure and self.frames >= 10 and self._first_t is not None and self._last_t - self._first_t >= 2.0:
      return (self.frames - 1) / (self._last_t - self._first_t)
    return self.fps

  def sync(self) -> None:
    """Make sure what's written so far is on the storage, not just in memory: a power cut then loses only what came
    after. The file's first sync also puts its directory entry on the storage, so a new file isn't lost either."""
    self.f.flush()
    os.fsync(self.f.fileno())

  def close(self) -> None:
    if self.f.closed:
      return
    f = self.f
    movi_end = f.tell()
    f.write(b'idx1' + struct.pack('<I', 16 * len(self._index)))
    f.write(b''.join(struct.pack('<4sIII', b'00dc', AVIIF_KEYFRAME, off, size) for off, size in self._index))
    end = f.tell()
    fps = self.actual_fps()
    for pos, value in ((self._avih_usec_pos, round(1_000_000 / fps)), (self._strh_rate_pos, round(fps * RATE_SCALE)),
                       (4, end - 8), (self._movi_list_pos + 4, movi_end - self._movi_list_pos - 8),
                       (self._avih_frames_pos, self.frames), (self._strh_length_pos, self.frames),
                       (self._avih_bufsize_pos, self.max_frame + 8), (self._strh_bufsize_pos, self.max_frame + 8)):
      f.seek(pos)
      f.write(struct.pack('<I', value))
    f.close()


def read_avi(path: Path, keep=None) -> tuple[tuple[int, int, float], Iterator[bytes | None]]:
  """((width, height, fps), the JPEG frames) of one of our MJPEG AVIs, read in order from the movi list.
  fps from the stream header's rate/scale (exact, can be 9.3), else the main header's microseconds per frame.
  `keep(n)` False: frame n is skipped over without reading it (None in its place)."""
  f = open(path, 'rb')
  try:
    head = f.read(4096)
    i = head.index(b'avih')
    usec, = struct.unpack_from('<I', head, i + 8)
    width, height = struct.unpack_from('<2I', head, i + 8 + 32)
    fps = 1_000_000 / usec if usec else 10.0
    j = head.find(b'vidsMJPG')
    if j >= 0:
      scale, rate = struct.unpack_from('<2I', head, j + 8 + 12)
      if scale and rate:
        fps = rate / scale
    movi = head.index(b'movi')
  except BaseException:
    f.close()
    raise

  def frames() -> Iterator[bytes]:
    n = -1
    with f:
      f.seek(movi + 4)
      while True:
        hdr = f.read(8)
        if len(hdr) < 8:
          return
        fourcc, size = hdr[:4], struct.unpack('<I', hdr[4:])[0]
        if fourcc != b'00dc':
          return  # idx1 (the end) or junk after a cut
        n += 1
        if keep is not None and not keep(n):
          f.seek(size + (size & 1), os.SEEK_CUR)
          yield None
          continue
        data = f.read(size)
        if len(data) < size:
          return  # cut off mid-frame
        if size & 1:
          f.read(1)
        yield data
  return (width, height, fps), frames()
