"""Sound output routing for soundd: USB speaker, alarm backup, and drive-narration playback.

- With UsbAudioOutput on and a USB audio device present, every sound plays through the USB device.
- With UsbAudioAlarmBackup on, the urgent alarms (the ones Quiet Mode never silences) also play on the
  built-in speaker, so a muted or failed USB speaker can't hide a take-control alarm.
- Drive narration (DriveNarrationSay, written by the UI) is mixed into the main output from pre-rendered
  clips (selfdrive/assets/sounds/narration/<voice>/), and never over an alert sound.

Kept free of sounddevice and messaging so it can be tested without audio hardware.
"""
import os
import subprocess
import wave
from pathlib import Path

import numpy as np

from openpilot.common.basedir import BASEDIR
from openpilot.common.hardware.usb import usb_playback_cards
from openpilot.selfdrive.ui.narration_text import CHIME, CHIME_FILE, clip_name, pause_after

ASOUND_CARDS = Path("/proc/asound/cards")
DEV_SND = Path("/dev/snd")
NARRATION_DIR = Path(BASEDIR) / "openpilot" / "selfdrive" / "assets" / "sounds" / "narration"
USB_HINT = "usb"
# voice clips get gentle compression on load: quiet syllables come up, peaks stay put, so speech sounds louder
# on the comma four's fixed-gain speaker (the chime is left as is)
COMP_BLOCK_S = 0.005  # envelope resolution
COMP_RELEASE_S = 0.08
COMP_THRESHOLD = 0.12  # envelope level where compression starts (full scale = 1)
COMP_RATIO = 3.0
COMP_PEAK = 0.97  # makeup gain brings the peak back up to this


def usb_card_present(cards_path: Path = ASOUND_CARDS) -> bool:
  """A USB audio card that can play sound is registered with ALSA (cheap to poll: a few small procfs reads).
  A webcam microphone (capture only) doesn't count."""
  return bool(usb_card_numbers(cards_path))


def usb_card_numbers(cards_path: Path = ASOUND_CARDS) -> list[int]:
  """ALSA card numbers of the USB audio cards that can play sound, from /proc/asound/cards (' 1 [Device ]: USB-Audio - ...')
  and each card's pcm*p entry. Capture-only cards (a webcam's microphone) are left out."""
  return usb_playback_cards(cards_path)


def fix_usb_audio_access(cards_path: Path = ASOUND_CARDS, dev_snd: Path = DEV_SND, run=subprocess.run) -> list[str]:
  """Give the audio group read/write on the USB cards' device files when this user can't open them.
  On AGNOS 20.6 a USB speaker's /dev/snd files aren't open to the audio group, so ALSA (aplay -l, PortAudio)
  doesn't list the card for soundd and everything plays on the built-in speaker. Returns the files it changed."""
  stuck = []
  for card in usb_card_numbers(cards_path):
    for f in sorted(dev_snd.glob(f"controlC{card}")) + sorted(dev_snd.glob(f"pcmC{card}D*p")):
      if not os.access(f, os.R_OK | os.W_OK):
        stuck.append(str(f))
  if stuck:
    run(["sudo", "-n", "chgrp", "audio", *stuck], check=False, timeout=5)
    run(["sudo", "-n", "chmod", "g+rw", *stuck], check=False, timeout=5)
  return stuck


def find_usb_output(devices) -> int | None:
  """Index of the first USB output device in sounddevice.query_devices(), or None."""
  for i, dev in enumerate(devices):
    if dev.get("max_output_channels", 0) > 0 and USB_HINT in str(dev.get("name", "")).lower():
      return i
  return None


def plan_outputs(devices, usb_enabled: bool, backup_enabled: bool) -> tuple[int | None, bool]:
  """(device for the main stream, whether to also open the built-in backup stream).
  None means the system default device, the built-in speaker."""
  usb = find_usb_output(devices) if usb_enabled else None
  return usb, usb is not None and backup_enabled


def _read_clip(path: Path) -> tuple[np.ndarray, int]:
  with wave.open(str(path), "rb") as w:
    if w.getnchannels() != 1 or w.getsampwidth() != 2:
      raise ValueError(f"{path}: expected mono 16-bit")
    return np.frombuffer(w.readframes(w.getnframes()), np.int16).astype(np.float32) / 32768.0, w.getframerate()


_clip_seconds_cache: dict[Path, float] = {}


def line_seconds(voice: str, parts: list[str], clip_dir: Path = NARRATION_DIR) -> float:
  """How long soundd will take to play a line (clips plus the pauses build() puts between them), from the wav headers.
  A missing clip counts as 0 s."""
  total = 0.0
  for i, part in enumerate(parts):
    path = clip_dir / CHIME_FILE if part == CHIME else clip_dir / voice / f"{clip_name(part)}.wav"
    if path not in _clip_seconds_cache:
      try:
        with wave.open(str(path), "rb") as w:
          _clip_seconds_cache[path] = w.getnframes() / w.getframerate()
      except (OSError, wave.Error, ZeroDivisionError):
        _clip_seconds_cache[path] = 0.0
    total += _clip_seconds_cache[path]
    if i < len(parts) - 1:
      total += pause_after(part)
  return total


def compress(x: np.ndarray, rate: int) -> np.ndarray:
  """Gentle speech compressor: blockwise peak envelope with instant attack and smooth release, ratio above a threshold,
  then makeup gain to COMP_PEAK. Runs once per clip when it's loaded."""
  if len(x) == 0:
    return x
  block = max(1, int(COMP_BLOCK_S * rate))
  n = -(-len(x) // block)
  peaks = np.abs(np.pad(x, (0, n * block - len(x)))).reshape(n, block).max(axis=1)
  env = np.empty(n, np.float32)
  level, release = 0.0, np.exp(-COMP_BLOCK_S / COMP_RELEASE_S)
  for i, p in enumerate(peaks):
    level = p if p > level else level * release + p * (1 - release)
    env[i] = level
  gain = np.where(env > COMP_THRESHOLD, (np.maximum(env, 1e-9) / COMP_THRESHOLD) ** (1 / COMP_RATIO - 1), 1.0)
  y = x * np.repeat(gain, block)[:len(x)]
  peak = np.abs(y).max()
  return (y * (COMP_PEAK / peak)).astype(np.float32) if peak > 0 else y


def _resample(x: np.ndarray, src: int, dst: int) -> np.ndarray:
  if src == dst or len(x) < 2:
    return x
  n = int(round(len(x) * dst / src))
  return np.interp(np.linspace(0, len(x) - 1, n), np.arange(len(x)), x).astype(np.float32)


class NarrationPlayer:
  """Joins clips into one buffer and hands it out block by block from soundd's audio callback."""

  def __init__(self, sample_rate: int, clip_dir: Path = NARRATION_DIR):
    self.sample_rate = sample_rate
    self.clip_dir = clip_dir
    self._cache: dict[tuple[str, str], np.ndarray] = {}
    self._buf = np.zeros(0, np.float32)
    self._pos = 0
    self.last_id = None
    self.volume: int | None = None  # % sent with the current line, overrides the DriveNarrationVolume setting

  def _clip(self, voice: str, text: str) -> np.ndarray:
    key = (voice, text) if text != CHIME else ("", CHIME)
    if key not in self._cache:
      path = self.clip_dir / CHIME_FILE if text == CHIME else self.clip_dir / voice / f"{clip_name(text)}.wav"
      x, rate = _read_clip(path)
      if text != CHIME:
        x = compress(x, rate)
      self._cache[key] = _resample(x, rate, self.sample_rate)
    return self._cache[key]

  def build(self, voice: str, parts: list[str]) -> np.ndarray:
    out = []
    for i, part in enumerate(parts):
      out.append(self._clip(voice, part))
      if i < len(parts) - 1:
        out.append(np.zeros(int(pause_after(part) * self.sample_rate), np.float32))
    return np.concatenate(out) if out else np.zeros(0, np.float32)

  def handle_request(self, request, now: float | None = None, max_age: float = 5.0) -> bool:
    """Start a DriveNarrationSay request ({"id", "time", "voice", "parts", optional "volume"}) once. Returns True if it started playing.
    Requests older than max_age seconds (time.monotonic, shared by all processes) are skipped, so a restart never replays an old line."""
    if not isinstance(request, dict) or request.get("id") is None or request.get("id") == self.last_id:
      return False
    self.last_id = request["id"]
    if now is not None and not (now - max_age <= float(request.get("time", 0)) <= now + max_age):
      return False
    voice, parts = str(request.get("voice", "")), request.get("parts") or []
    if not voice or os.sep in voice or not isinstance(parts, list):
      return False
    try:
      buf = self.build(voice, [str(p) for p in parts])
    except (OSError, ValueError, EOFError):
      return False  # missing or bad clip: skip this line rather than play half of it
    vol = request.get("volume")
    self.volume = int(vol) if isinstance(vol, (int, float)) and not isinstance(vol, bool) else None
    self._buf, self._pos = buf, 0  # a new line replaces whatever was still playing
    return len(buf) > 0

  @property
  def playing(self) -> bool:
    return self._pos < len(self._buf)

  def stop(self) -> None:
    self._pos = len(self._buf)

  def read(self, frames: int) -> np.ndarray:
    out = np.zeros(frames, np.float32)
    n = min(frames, len(self._buf) - self._pos)
    if n > 0:
      out[:n] = self._buf[self._pos:self._pos + n]
      self._pos += n
    return out


def narration_gain(volume_pct: int) -> float:
  """Narration level: the user's volume setting as is (100% = full scale), whatever the cabin noise."""
  return max(0.0, min(1.0, volume_pct / 100.0))
