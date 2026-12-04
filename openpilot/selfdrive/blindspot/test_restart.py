import os
import sys

from openpilot.selfdrive.blindspot import restart


class _Params(dict):
  def put_bool(self, k, v):
    self[k] = v

  def get_bool(self, k):
    return bool(self.get(k))


def test_a_restart_cut_short_by_a_reboot_is_undone(tmp_path):
  note = tmp_path / 'restart_pending'
  p = _Params(BlindspotCam=False)
  assert not restart.restore(p, note)  # no note: off because you turned it off, stays off
  note.touch()
  assert not restart.restore(p, note)  # a restart going on right now
  os.utime(note, (1, 1))
  assert restart.restore(p, note) and p['BlindspotCam'] is True and not note.exists()


def test_the_helper_notes_turns_off_and_on_and_clears_the_note(tmp_path, monkeypatch):
  import types
  note = tmp_path / 'sub' / 'restart_pending'
  log = []

  class Params:
    def put_bool(self, k, v):
      log.append((k, v, note.exists()))
  monkeypatch.setitem(sys.modules, 'openpilot.common.params', types.SimpleNamespace(Params=Params))
  exec(restart.helper_code(0.0, note), {})
  assert log == [('BlindspotCam', False, True), ('BlindspotCam', True, True)]  # the note is there while it's off
  assert not note.exists()
