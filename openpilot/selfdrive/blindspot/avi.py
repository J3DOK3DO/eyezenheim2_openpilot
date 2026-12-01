"""Minimal MJPEG AVI writer: the webcam's JPEG frames go into the file as they are, with no re-encoding, so recording
video costs about as little CPU as saving files. Plays in VLC (Windows, Mac, phones), the Windows Media Player /
Films & TV apps, and anything built on ffmpeg. QuickTime on a Mac doesn't open AVI: use VLC or IINA there.

Layout: RIFF 'AVI ' [ LIST hdrl [avih, LIST strl [strh, strf]] ] [ LIST movi [00dc ...] ] [idx1]
The frame counts and sizes are patched in, and the index written, by close(). A file cut off by a power loss has no
index; VLC offers to repair it on open, and ffmpeg plays it as is.
"""
import os
import struct
from typing import BinaryIO

AVIF_HASINDEX = 0x10
AVIIF_KEYFRAME = 0x10


class MjpegAviWriter:
  def __init__(self, path, width: int, height: int, fps: int):
    self.width, self.height, self.fps = width, height, fps
    self.frames = 0
    self.max_frame = 0
    self._index: list[tuple[int, int]] = []  # (offset from the 'movi' fourcc, size)
    self.f: BinaryIO = open(path, 'wb')
    self._write_headers()

  def _write_headers(self) -> None:
    w, h, fps = self.width, self.height, self.fps
    avih = struct.pack('<14I', 1_000_000 // fps, 0, 0, AVIF_HASINDEX, 0, 0, 1, 0, w, h, 0, 0, 0, 0)
    strh = b'vidsMJPG' + struct.pack('<IHHIIIIIIIIhhhh', 0, 0, 0, 0, 1, fps, 0, 0, 0, 0xFFFFFFFF, 0, 0, 0, w, h)
    strf = struct.pack('<IiiHH4sIiiII', 40, w, h, 1, 24, b'MJPG', w * h * 3, 0, 0, 0, 0)
    strl = b'strl' + self._chunk(b'strh', strh) + self._chunk(b'strf', strf)
    hdrl = b'hdrl' + self._chunk(b'avih', avih) + self._chunk(b'LIST', strl)
    f = self.f
    f.write(b'RIFF' + b'\0\0\0\0' + b'AVI ')
    f.write(b'LIST' + struct.pack('<I', len(hdrl)) + hdrl)
    # where the patched fields live: avih total frames is the 5th field, strh length the 9th after the fourccs
    self._avih_frames_pos = 12 + 8 + 4 + 8 + 16
    self._avih_bufsize_pos = 12 + 8 + 4 + 8 + 28
    strh_data_pos = 12 + 8 + 4 + (8 + len(avih)) + 8 + 4 + 8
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
    for pos, value in ((4, end - 8), (self._movi_list_pos + 4, movi_end - self._movi_list_pos - 8),
                       (self._avih_frames_pos, self.frames), (self._strh_length_pos, self.frames),
                       (self._avih_bufsize_pos, self.max_frame + 8), (self._strh_bufsize_pos, self.max_frame + 8)):
      f.seek(pos)
      f.write(struct.pack('<I', value))
    f.close()
