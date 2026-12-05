import json
import os
import time

import numpy as np
import pytest

from openpilot.selfdrive.blindspot import audio, dashcam
from openpilot.selfdrive.blindspot.test_dashcam import T0, _record

R = audio.RATE


@pytest.fixture(autouse=True)
def _same_boot(monkeypatch, tmp_path):
  monkeypatch.setattr(dashcam, 'boot_id', lambda: 'abcd1234')
  monkeypatch.setattr(dashcam, 'LOCK_PATH', str(tmp_path / 'lock'))


def _mic(d, start_s, seconds, value, boot='abcd1234'):
  d.mkdir(parents=True, exist_ok=True)
  p = audio.mic_path(d, boot, start_s)
  p.write_bytes(np.full(int(seconds * R), value, '<i2').tobytes())
  return p


def _samples(b):
  return np.frombuffer(b, '<i2')


def test_a_minutes_sound_lined_up_with_silence_where_the_mic_was_out(tmp_path):
  _mic(tmp_path, 999.5, 2, 100)  # started half a second before the minute: that half isn't in it
  _mic(tmp_path, 1003.0, 1, 200)  # restarted after a gap
  _mic(tmp_path, 1001.0, 9, 300, boot='ffff0000')  # another boot's clock: not this minute
  s = _samples(audio.pcm(tmp_path, 'abcd1234', 1000.0, 5.0))
  assert len(s) == 5 * R
  assert set(s[:int(1.5 * R)]) == {100}
  assert set(s[int(1.5 * R):3 * R]) == {0}
  assert set(s[3 * R:4 * R]) == {200}
  assert set(s[4 * R:]) == {0}
  assert audio.pcm(tmp_path, 'abcd1234', 2000.0, 5.0) is None  # the mic heard nothing of it


def test_a_separate_mic_not_a_cameras(tmp_path):
  usb = tmp_path / "devices/usb3/3-1"
  for port, card in (("3-1.2", 2), ("3-1.4.2", 3)):
    snd = usb / port / f"{port}:1.0" / "sound" / f"card{card}"
    snd.mkdir(parents=True)
    os.symlink(snd, tmp_path / f"pcmC{card}D0c")
  os.symlink(usb / "3-1.2", tmp_path / "pcmC2D0p")  # playback: not a mic
  found = audio.mics(tmp_path)
  assert found == {"3-1.2": 2, "3-1.4.2": 3}
  assert audio.pick(found, ["3-1.1", "3-1.2"]) == 3  # the right camera's own mic is left alone
  assert audio.pick({"3-1.2": 2}, ["3-1.2"]) is None


def test_mic_records_only_while_recording(tmp_path, monkeypatch):
  started = []

  class P:
    def poll(self):
      return None

    def terminate(self):
      started.append('stop')

    def wait(self, timeout=None):
      return 0

  monkeypatch.setattr(audio, 'start', lambda out, card, sudo=False: started.append((out.parent, card)) or P())
  m = audio.Mic(find=lambda: {"3-1.4.2": 3})
  m.update(None, True, ["3-1.1"], 'abcd1234', 0.0)
  assert started == []
  m.update(tmp_path, False, ["3-1.1"], 'abcd1234', 0.0)  # the mic setting off
  assert started == []
  m.update(tmp_path, True, ["3-1.1"], 'abcd1234', 0.0)
  m.update(tmp_path, True, ["3-1.1"], 'abcd1234', 1.0)  # already going
  assert started == [(tmp_path, 3)] and m.recording
  m.update(None, True, ["3-1.1"], 'abcd1234', 2.0)  # recording stopped
  assert started[-1] == 'stop' and not m.recording


def test_front_minutes_get_the_sound_in_hd_lowres_and_upload(tmp_path):
  import av
  _record(tmp_path, 'front', 2)  # two 2 s "minutes" at monotonic 1000 and 1060
  _record(tmp_path, 'left', 1)
  front = tmp_path / 'HD' / 'Front'
  _mic(front, 999.0, 70, 500)
  now = time.time() + 100  # noqa: TID251  (file times are wall clock)
  os.utime(next(front.glob('.mic_*')), (now - 60, now - 60))  # arecord stopped a while ago
  made = dashcam.convert(tmp_path, T0 - 1000.0, now=now)
  assert len(made) == 3

  def streams(p):
    with av.open(str(p)) as c:
      a = c.streams.audio
      dur = sum(f.samples for f in c.decode(a[0])) / a[0].rate if a else None
      return len(c.streams.video), dur

  for p in (front / '2026-12-04_08-39-39_front.mp4', tmp_path / 'LowRes' / 'Front' / '2026-12-04_08-39-39_front.mp4'):
    v, dur = streams(p)
    assert v == 1 and dur == pytest.approx(2.0, abs=0.15)  # the sound (plus AAC padding), cut to the picture's 2 s
  assert streams(tmp_path / 'LowRes' / 'Left' / '2026-12-04_08-39-39_left.mp4')[1] is None  # only the front's
  assert not list(front.glob('.mic_*'))  # its minutes made: the mic's file deleted

  ups = dashcam.join_ready(tmp_path, final=True)
  up = next(p for p in ups if p.parent.name == 'Front')
  v, dur = streams(up)
  assert v == 1 and dur == pytest.approx(4.0, abs=0.3)  # both minutes' sound, joined


def test_mic_file_kept_while_a_minute_still_needs_it(tmp_path):
  works = _record(tmp_path, 'front', 1, real=False)
  front = tmp_path / 'HD' / 'Front'
  p = _mic(front, 999.0, 70, 1)
  now = time.time() + 100  # noqa: TID251
  os.utime(p, (now - 60, now - 60))
  assert audio.done_with(front, now) == []
  works[0].unlink()
  assert audio.done_with(front, now) == [p]


def test_screen_told_while_the_mic_records(tmp_path, monkeypatch):
  path = str(tmp_path / 'mic.json')
  m = audio.Mic(find=dict)
  monkeypatch.setattr(audio.Mic, 'recording', property(lambda self: self.proc is not None))
  m.show(path)
  assert not os.path.exists(path)
  m.proc = object()
  m.show(path)
  assert json.loads(open(path).read())['pid'] == os.getpid()
  m.proc = None
  m.show(path)
  assert not os.path.exists(path)


def test_screen_told_while_a_video_goes_up(tmp_path, monkeypatch):
  path = str(tmp_path / 'up.json')
  monkeypatch.setattr(dashcam, 'UPLOADING_PATH', path)
  root = tmp_path / 'card'
  (root / 'Upload' / 'Front').mkdir(parents=True)
  (root / 'Upload' / 'Front' / '2026-01-02_03-04-05_front_5minute.mp4').write_bytes(b'x')
  seen = []
  dashcam.upload_waiting(root, run=lambda cmd: seen.append(json.loads(open(path).read())['file']) or 0)
  assert seen == ['2026-01-02_03-04-05_front_5minute.mp4']
  assert not os.path.exists(path)  # done: the icon goes away
