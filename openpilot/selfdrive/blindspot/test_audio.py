import os
import wave

from openpilot.selfdrive.blindspot import audio


def _raw(d, start_s, samples, value):
  p = d / f"audio_{int(start_s * 1000)}.raw"
  p.write_bytes(value.to_bytes(2, 'little', signed=True) * samples)
  return p


def test_join_lines_the_sound_up_with_the_video(tmp_path):
  r = audio.RATE
  _raw(tmp_path, 999.5, r * 2, 100)   # started half a second before the first frame: that half is dropped
  _raw(tmp_path, 1003.0, r, 200)      # restarted after a gap: silence in between
  out = audio.join(tmp_path, tmp_path / 'drive_000000.wav', 1000.0, 5.0)
  with wave.open(str(out)) as w:
    assert (w.getframerate(), w.getnchannels(), w.getsampwidth()) == (r, 1, 2)
    data = w.readframes(w.getnframes())
  s = [int.from_bytes(data[i:i + 2], 'little', signed=True) for i in range(0, len(data), 2)]
  assert len(s) == 4 * r                  # 1.5 s + 1.5 s silence + 1 s; then nothing, so it ends there
  assert set(s[:int(1.5 * r)]) == {100}
  assert set(s[int(1.5 * r):3 * r]) == {0}
  assert set(s[3 * r:]) == {200}
  assert not list(tmp_path.glob('*.partial'))


def test_join_cuts_at_the_videos_end_and_none_without_sound(tmp_path):
  assert audio.join(tmp_path, tmp_path / 'd.wav', 1000.0, 5.0) is None
  _raw(tmp_path, 1000.0, audio.RATE * 9, 7)
  with wave.open(str(audio.join(tmp_path, tmp_path / 'd.wav', 1000.0, 2.0))) as w:
    assert w.getnframes() == 2 * audio.RATE


def test_a_separate_mic_not_a_cameras(tmp_path):
  usb = tmp_path / "devices/usb3/3-1"
  for port, card in (("3-1.2", 2), ("3-1.1", 1)):
    snd = usb / port / f"{port}:1.2" / "sound" / f"card{card}"
    snd.mkdir(parents=True)
    os.symlink(snd, tmp_path / f"pcmC{card}D0c")
  os.symlink(usb / "3-1.1", tmp_path / "pcmC1D0p")  # playback: not a mic
  found = audio.mics(tmp_path)
  assert found == {"3-1.2": 2, "3-1.1": 1}
  assert audio.pick(found, {"left": "3-1.2", "rear": "3-1.1"}) is None  # only the cameras' own mics: none
  assert audio.pick(found, {"left": "3-1.2"}) == 1  # 3-1.1 isn't a recording camera: a separate mic
  assert audio.pick({}, {"rear": "3-1.1"}) is None
