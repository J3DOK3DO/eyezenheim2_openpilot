"""The cabin sound, from a webcam's microphone, next to the dashcam's videos (BlindspotMic, off by default).

AGNOS's kernel has snd-usb-audio, so a webcam's mic is an ALSA card (/proc/asound/cards: "USB-Audio - OBSBOT Tiny")
while the recorder reads the same camera's video over libusb. While a recording runs, `arecord` writes the mic's sound
as raw 16 kHz mono 16-bit samples to audio_<start ms>.raw in the recording's folder (a new file if it has to be
restarted; the name says when it started). After the drive, stitch.py puts them on one timeline starting with the
first camera's first frame, as drive_<time>.wav: drop it under the videos in an editor and it lines up.

Which mic: a separate USB microphone. Not a recording camera's own mic: taking a webcam's sound starved its video
(the cameras kept dropping), so the cameras' mics are left alone.
In California, recording a conversation generally needs everyone's consent: tell passengers, or turn it off.
"""
import os
import subprocess
import time
import wave
from pathlib import Path

PARAM = "BlindspotMic"
RATE = 16000  # Hz, mono, 16-bit: speech and road noise, ~1.9 MB a minute
SAMPLE_BYTES = 2
SYS_SOUND = Path('/sys/class/sound')


def mics(sys_sound: Path = SYS_SOUND) -> dict[str, int]:
  """USB port (3-1.2) -> ALSA card number, for each USB sound card that can record."""
  out = {}
  try:
    entries = list(sys_sound.iterdir())
  except OSError:
    return out
  for e in entries:
    if not e.name.startswith('pcmC') or not e.name.endswith('c'):  # pcmC1D0c: card 1, device 0, capture
      continue
    try:
      card = int(e.name[4:e.name.index('D')])
      dev_path = os.path.realpath(e / 'device')  # .../usb3/3-1/3-1.2/3-1.2:1.2/sound/card1
    except (OSError, ValueError):
      continue
    parts = dev_path.split('/')
    intf = next((p for p in parts if ':' in p and '-' in p), None)  # 3-1.2:1.2
    if intf:
      out.setdefault(intf.split(':')[0], card)
  return out


def pick(found: dict[str, int], ports: dict) -> int | None:
  """The card to record from: a USB mic that isn't one of the recording cameras. A camera's own mic is skipped: with
  its sound taken by the kernel's driver, an OBSBOT and a Sonix webcam stopped sending video every few seconds
  (frames 0, 136 drops in 13 minutes), so the cabin sound needs a separate USB mic."""
  cams = {p for p in ports.values() if p}
  return next((card for port, card in sorted(found.items()) if port not in cams), None)


def start(rec_dir: Path, card: int, wall: float, sudo: bool = False) -> subprocess.Popen | None:
  """Start recording card `card` into rec_dir/audio_<wall ms>.raw."""
  out = rec_dir / f"audio_{int(wall * 1000)}.raw"
  cmd = ['arecord', '-q', '-D', f'plughw:{card},0', '-f', 'S16_LE', '-r', str(RATE), '-c', '1', '-t', 'raw', str(out)]
  if sudo:
    cmd = ['sudo', '-n'] + cmd
  try:
    return subprocess.Popen(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
  except OSError:
    return None


def stop(proc: subprocess.Popen | None) -> None:
  if proc is None or proc.poll() is not None:
    return
  proc.terminate()  # arecord closes the file cleanly on SIGTERM
  try:
    proc.wait(timeout=2)
  except subprocess.TimeoutExpired:
    proc.kill()


def started_ms(p: Path) -> int | None:
  try:
    return int(p.stem.split('_', 1)[1])
  except (IndexError, ValueError):
    return None


def join(rec_dir: Path, out: Path, t0: float, duration: float) -> Path | None:
  """drive_<time>.wav from rec_dir's audio_*.raw: each placed at its start time from t0 (silence in gaps, the part
  before t0 dropped), cut at `duration`. None if there's no sound."""
  raws = sorted((p for p in rec_dir.glob('audio_*.raw') if started_ms(p) is not None), key=started_ms)
  if not raws:
    return None
  total = int(duration * RATE)
  tmp = out.with_name(out.name + '.partial')
  pos = 0  # samples written
  with wave.open(str(tmp), 'wb') as w:
    w.setnchannels(1)
    w.setsampwidth(SAMPLE_BYTES)
    w.setframerate(RATE)
    for raw in raws:
      at = round((started_ms(raw) / 1000 - t0) * RATE)
      skip = max(0, pos - at)  # overlap with what's written, or before t0: drop those samples
      if at > pos:
        gap = min(at, total) - pos
        w.writeframes(b'\0' * (gap * SAMPLE_BYTES))
        pos += gap
      with open(raw, 'rb') as f:
        f.seek(skip * SAMPLE_BYTES)
        while pos < total:
          chunk = f.read(min(1 << 20, (total - pos) * SAMPLE_BYTES))
          chunk = chunk[:len(chunk) - len(chunk) % SAMPLE_BYTES]
          if not chunk:
            break
          w.writeframes(chunk)
          pos += len(chunk) // SAMPLE_BYTES
  if pos == 0:
    tmp.unlink()
    return None
  tmp.replace(out)
  return out


class Mic:
  """The recorder's mic: started with a recording, restarted if arecord stops, stopped with it."""
  RETRY_S = 10.0

  def __init__(self):
    self.proc: subprocess.Popen | None = None
    self.rec_dir: Path | None = None
    self.next_try = 0.0
    self.sudo = False

  def update(self, rec_dir: Path | None, on: bool, ports: dict, now: float) -> None:
    if not on or rec_dir is None:
      self.close()
      return
    if rec_dir != self.rec_dir:
      self.close()
      self.rec_dir = rec_dir
    if self.proc is not None and self.proc.poll() is None:
      return
    if self.proc is not None and not self.sudo:
      self.sudo = True  # it stopped: maybe /dev/snd isn't ours, try once with sudo
      self.next_try = 0.0
    self.proc = None
    if now < self.next_try:
      return
    self.next_try = now + self.RETRY_S
    card = pick(mics(), ports)
    if card is not None:
      self.proc = start(rec_dir, card, time.time(), self.sudo)  # noqa: TID251

  def close(self) -> None:
    stop(self.proc)
    self.proc = None
    self.rec_dir = None
