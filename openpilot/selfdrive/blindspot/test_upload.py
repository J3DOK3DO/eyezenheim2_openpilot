import json
import os
import signal
import time

from openpilot.selfdrive.blindspot import upload


def _rec(root, name, files=("drive_100000.avi",), age=600):
  d = root / name
  d.mkdir()
  for f in files:
    (d / f).write_bytes(b"x")
    old = time.time() - age
    os.utime(d / f, (old, old))
  return d


def test_configured(tmp_path):
  rclone, conf = tmp_path / "rclone", tmp_path / "rclone.conf"
  assert not upload.configured(rclone, conf)
  rclone.write_text("#!/bin/sh\n")
  rclone.chmod(0o755)
  conf.write_text("[other]\ntype = drive\n")
  assert not upload.configured(rclone, conf)  # no [gdrive]
  conf.write_text("[gdrive]\ntype = drive\n")
  assert upload.configured(rclone, conf)
  (tmp_path / "off").touch()
  assert not upload.configured(rclone, conf)


def test_pending_skips_done_unjoined_and_live(tmp_path):
  done = _rec(tmp_path, "rec_00000001--20261201_090000")
  (done / upload.MARKER).touch()
  todo = _rec(tmp_path, "rec_00000002--20261201_100000", ("drive_100000.avi", "drive_100000.json"))
  _rec(tmp_path, "rec_00000003--20261201_110000", ("0000_110000.avi",))  # not joined yet
  _rec(tmp_path, "rec_00000004--20261201_120000", ("drive_120000.avi.partial",))  # joining
  (tmp_path / "rec_00000005--unsynced").mkdir()  # empty
  _rec(tmp_path, "rec_00000006--20261201_130000", ("000001.jpg", "000002.jpg"))  # JPEG frames: no joined video
  assert upload.pending(tmp_path, active_s=10) == [todo]


def test_uploads_each_folder_and_marks_it(tmp_path):
  a = _rec(tmp_path, "rec_00000001--20261201_090000")
  b = _rec(tmp_path, "rec_00000002--20261201_100000")
  calls = []
  st = tmp_path / "st.json"
  assert upload.upload_all(tmp_path, is_enabled=lambda: True,
                           lock_path=str(tmp_path / 'lock'), run=lambda cmd: calls.append(cmd) or 0, status_path=str(st)) is True
  # each video straight into comma-dashcam/, named for when the drive started; no folders, nothing else
  assert [c[:4] for c in calls] == [
    [str(upload.RCLONE), "copyto", str(a / "drive_100000.avi"), "gdrive:comma-dashcam/2026-12-01_09-00-00.avi"],
    [str(upload.RCLONE), "copyto", str(b / "drive_100000.avi"), "gdrive:comma-dashcam/2026-12-01_10-00-00.avi"]]
  assert (a / upload.MARKER).exists() and (b / upload.MARKER).exists()
  assert json.loads(st.read_text())["state"] == "uploaded"
  assert upload.upload_all(tmp_path, is_enabled=lambda: True,
                           lock_path=str(tmp_path / 'lock'), run=lambda cmd: 1 / 0, status_path=str(st)) is None  # nothing left


def test_failure_is_retried_next_time_and_quota_stops_the_rest(tmp_path):
  a = _rec(tmp_path, "rec_00000001--20261201_090000")
  b = _rec(tmp_path, "rec_00000002--20261201_100000")
  calls = []
  assert upload.upload_all(tmp_path, is_enabled=lambda: True,
                           lock_path=str(tmp_path / 'lock'), run=lambda cmd: calls.append(cmd) or 7, status_path=str(tmp_path / "s")) is False
  assert len(calls) == 1  # out of space / unreachable: don't try the rest
  assert not (a / upload.MARKER).exists()
  assert upload.pending(tmp_path) == [a, b]


def test_car_driving_off_stops_it(tmp_path):
  a = _rec(tmp_path, "rec_00000001--20261201_090000")
  _rec(tmp_path, "rec_00000002--20261201_100000")
  calls = []

  def run(cmd):
    calls.append(cmd)
    os.kill(os.getpid(), signal.SIGTERM)  # blindspotd: out of park
    return 143
  st = tmp_path / "st.json"
  assert upload.upload_all(tmp_path, is_enabled=lambda: True,
                           lock_path=str(tmp_path / 'lock'), run=run, status_path=str(st)) is False
  assert len(calls) == 1 and not (a / upload.MARKER).exists()
  assert json.loads(st.read_text())["state"] == "stopped"


def test_turning_the_setting_off_stops_after_the_current_folder(tmp_path):
  a = _rec(tmp_path, "rec_00000001--20261201_090000")
  b = _rec(tmp_path, "rec_00000002--20261201_100000")
  on = [True]

  def run(cmd):
    on[0] = False  # turned off in settings while the first folder uploads
    return 0
  assert upload.upload_all(tmp_path, run=run, is_enabled=lambda: on[0], lock_path=str(tmp_path / 'lock'), status_path=str(tmp_path / "s")) is False
  assert (a / upload.MARKER).exists() and not (b / upload.MARKER).exists()


def test_only_one_upload_at_a_time(tmp_path):
  import fcntl
  _rec(tmp_path, "rec_00000001--20261201_090000")
  lock = tmp_path / "lock"
  with open(lock, "w") as held:
    fcntl.flock(held, fcntl.LOCK_EX | fcntl.LOCK_NB)  # the automatic upload is running
    calls = []
    assert upload.upload_all(tmp_path, run=lambda cmd: calls.append(cmd) or 0, is_enabled=lambda: True,
                             lock_path=str(lock), status_path=str(tmp_path / "s")) is None
    assert calls == []
  assert upload.upload_all(tmp_path, run=lambda cmd: 0, is_enabled=lambda: True, lock_path=str(lock),
                           status_path=str(tmp_path / "s")) is True  # free again once it's done


def test_places_card_then_comma_each_once(tmp_path, monkeypatch):
  card, internal = tmp_path / "card" / "blindspot", tmp_path / "internal"
  card.mkdir(parents=True)
  internal.mkdir()
  monkeypatch.setattr(upload.storage, "MOUNT_POINT", tmp_path / "card")
  monkeypatch.setattr(upload.storage, "INTERNAL_DIR", internal)
  assert upload.places(card, card_mounted=True) == [card, internal]
  assert upload.places(internal, card_mounted=True) == [internal, card]
  assert upload.places(internal, card_mounted=False) == [internal]
  assert upload.places(None, card_mounted=True) == [card, internal]


def test_upload_everywhere_stops_when_the_car_drives_off(tmp_path, monkeypatch):
  monkeypatch.setattr(upload, "enabled", lambda: True)
  done = []

  def fake(d, active_s=None):
    done.append(d)
    upload.stop_requested = d.name == "a"  # drove off during the first place
    return False if d.name == "a" else True
  assert upload.upload_everywhere([tmp_path / "a", tmp_path / "b"], upload=fake) is False
  assert [d.name for d in done] == ["a"]
  done.clear()
  assert upload.upload_everywhere([tmp_path / "b", tmp_path / "c"], upload=fake) is True
  assert [d.name for d in done] == ["b", "c"]


def test_video_names():
  n = upload.video_name
  assert n("rec_00000024--20261202_093006", "drive_093006.avi") == "2026-12-02_09-30-06.avi"
  assert n("rec_00000024--20261202_093006", "drive_093006_left_2.avi") == "2026-12-02_09-30-06_left_2.avi"
  assert n("rec_20261130_152948", "drive_152948_rear.avi") == "2026-11-30_15-29-48_rear.avi"  # before the counter
  assert n("rec_00000003--unsynced", "drive_000102.avi") == "rec_00000003--unsynced_drive_000102.avi"


def test_only_the_joined_videos_go_up_one_command_each(tmp_path):
  d = _rec(tmp_path, "rec_00000005--20261202_080311",
           ("drive_080311_left.avi", "drive_080311_rear.avi", "drive_080311.json", "0000_080311.avi.partial"))
  cmds = upload.rclone_commands(d)
  assert [c[3] for c in cmds] == ["gdrive:comma-dashcam/2026-12-02_08-03-11/2026-12-02_08-03-11_left.avi",
                                  "gdrive:comma-dashcam/2026-12-02_08-03-11/2026-12-02_08-03-11_rear.avi"]


def test_one_camera_goes_straight_into_the_folder(tmp_path):
  d = _rec(tmp_path, "rec_00000005--20261202_080311", ("drive_080311.avi", "drive_080311_2.avi"))
  assert [c[3] for c in upload.rclone_commands(d)] == ["gdrive:comma-dashcam/2026-12-02_08-03-11.avi",
                                                       "gdrive:comma-dashcam/2026-12-02_08-03-11_2.avi"]
  assert upload.drive_folder("rec_00000003--unsynced", ["drive_000102_left.avi"]) == "undated_rec_00000003--unsynced"


def test_a_folder_is_marked_only_when_every_video_went_up(tmp_path):
  d = _rec(tmp_path, "rec_00000005--20261202_080311", ("drive_080311_left.avi", "drive_080311_rear.avi"))
  codes = iter([0, 1])
  assert upload.upload_all(tmp_path, is_enabled=lambda: True, lock_path=str(tmp_path / 'lock'),
                           run=lambda cmd: next(codes), status_path=str(tmp_path / "s")) is False
  assert not (d / upload.MARKER).exists()


def test_flatten_moves_old_folders_into_named_videos():
  calls = []
  listing = {"gdrive:comma-dashcam": "rec_00000023--20261202_092855/\nrec_00000024--20261202_093006/\n",
             "gdrive:comma-dashcam/rec_00000023--20261202_092855": ("drive_092855.avi|2026-12-02 09:31:00\n" +
                                                                    "drive_092855.json|2026-12-02 09:31:00\n"),
             "gdrive:comma-dashcam/rec_00000024--20261202_093006": "drive_093006.avi|2026-12-02 09:31:00\n"}

  def run_out(cmd):
    calls.append(cmd)
    if cmd[1] == "lsf":
      return 0, listing[cmd[2]]
    return (1 if "093006.avi" in cmd[2] else 0), ""  # the second move fails: that folder stays
  assert upload.flatten(run_out) == (1, 1)
  acts = [(c[1], c[2], c[3] if c[1] == "moveto" else None) for c in calls if c[1] != "lsf"]
  assert acts == [
    ("moveto", "gdrive:comma-dashcam/rec_00000023--20261202_092855/drive_092855.avi", "gdrive:comma-dashcam/2026-12-02_09-28-55.avi"),
    ("purge", "gdrive:comma-dashcam/rec_00000023--20261202_092855", None),
    ("moveto", "gdrive:comma-dashcam/rec_00000024--20261202_093006/drive_093006.avi", "gdrive:comma-dashcam/2026-12-02_09-30-06.avi")]
