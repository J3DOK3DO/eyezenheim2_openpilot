
from openpilot.selfdrive.blindspot import upload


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


def test_video_names():
  n = upload.video_name
  assert n("rec_00000024--20261202_093006", "drive_093006.avi") == "2026-12-02_09-30-06.avi"
  assert n("rec_00000024--20261202_093006", "drive_093006_left_2.avi") == "2026-12-02_09-30-06_left_2.avi"
  assert n("rec_20261130_152948", "drive_152948_rear.avi") == "2026-11-30_15-29-48_rear.avi"  # before the counter
  assert n("rec_00000003--unsynced", "drive_000102.avi") == "rec_00000003--unsynced_drive_000102.avi"
