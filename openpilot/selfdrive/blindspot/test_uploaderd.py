import types

from openpilot.selfdrive.blindspot import uploaderd as ud


def _sm(home=True):
  return types.SimpleNamespace(home=home)


def _setup(monkeypatch, tmp_path, pending=True, card=False):
  ran, unmounted = [], []
  monkeypatch.setattr(ud, 'on_home_wifi', lambda sm: sm.home)
  monkeypatch.setattr(ud.upload, 'enabled', lambda: True)
  monkeypatch.setattr(ud.upload, 'configured', lambda: True)
  monkeypatch.setattr(ud.stitch, 'stitch_running', lambda: False)
  monkeypatch.setattr(ud.storage, 'is_mounted', lambda: False)
  monkeypatch.setattr(ud.storage, 'mount_card', lambda: tmp_path if card else None)
  monkeypatch.setattr(ud.storage, 'unmount_card', lambda: unmounted.append(1))
  monkeypatch.setattr(ud.upload, 'places', lambda _d: [tmp_path])
  monkeypatch.setattr(ud, 'waiting', lambda dirs: pending)
  monkeypatch.setattr(ud.subprocess, 'run', lambda cmd, **kw: (ran.append(cmd), types.SimpleNamespace(returncode=0))[1])
  return ran, unmounted


def test_uploads_when_parked_on_home_wifi(monkeypatch, tmp_path):
  ran, _ = _setup(monkeypatch, tmp_path)
  assert ud.run_once(_sm()) is True
  assert ran and ran[0][-2:] == [str(ud.ACTIVE_S), '--upload'] and str(ud.storage.INTERNAL_DIR) in ran[0]


def test_not_on_a_hotspot_or_with_nothing_waiting(monkeypatch, tmp_path):
  ran, _ = _setup(monkeypatch, tmp_path)
  assert ud.run_once(_sm(home=False)) is None  # a phone hotspot or cell
  ran2, unmounted = _setup(monkeypatch, tmp_path, pending=False, card=True)
  assert ud.run_once(_sm()) is None and unmounted == [1]  # mounted to look, nothing there: unmounted again
  assert ran == [] and ran2 == []


def test_the_card_is_mounted_for_it_and_stitch_unmounts_it(monkeypatch, tmp_path):
  ran, unmounted = _setup(monkeypatch, tmp_path, card=True)
  assert ud.run_once(_sm()) is True
  assert ran[0][-1] == '--unmount' and unmounted == []


def test_waiting_finds_unjoined_and_unuploaded_drives(tmp_path):
  import os
  rec = tmp_path / "rec_00000050--20261205_100000"
  rec.mkdir()
  seg = rec / "left_0000_100000.avi"
  seg.write_bytes(b'x')
  assert not ud.waiting([tmp_path])  # still being written
  os.utime(seg, (1, 1))
  assert ud.waiting([tmp_path])  # finished, not joined yet
