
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
