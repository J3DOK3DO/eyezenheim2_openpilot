import time

from openpilot.selfdrive.blindspot import timestamps as ts


def test_speed_is_the_nearest_reading_and_none_when_stale():
  speeds = [(100.0, 10.0), (101.0, 20.0), (110.0, 30.0)]
  assert ts.speed_at(speeds, 100.4) == 10.0
  assert ts.speed_at(speeds, 100.6) == 20.0
  assert ts.speed_at(speeds, 105.5) is None  # 4.5 s from any reading
  assert ts.speed_at([], 100.0) is None


def test_log_and_read_back_skips_a_cut_off_line(tmp_path):
  ts.log_speed(tmp_path, 200.0, 13.4)
  ts.log_speed(tmp_path, 199.0, 12.0)
  with open(tmp_path / ts.SPEED_FILE, 'a') as f:
    f.write("201.0,")  # power cut mid-line
  assert ts.read_speeds(tmp_path) == [(199.0, 12.0), (200.0, 13.4)]


def test_one_subtitle_a_second_with_day_date_time_and_big_speed(tmp_path):
  start = time.mktime(time.strptime('20261203234207', '%Y%m%d%H%M%S'))
  srt_p, ass_p = ts.write_subtitles(tmp_path / 'drive_234207', start, 4.5, [(start, 20.0), (start + 0.9, 20.0)])
  srt = srt_p.read_text()
  assert srt.count(' --> ') == 5
  assert "00:00:00,000 --> 00:00:01,000\nThu Dec 3, 2026  11:42:07 PM" in srt and "<b>45 mph</b>" in srt
  assert srt.rstrip().endswith("11:42:11 PM")  # no reading within 3 s of the last second: no speed
  ass = ass_p.read_text()
  assert "Thursday, Dec 3, 2026" in ass and "{\\fs42\\c&HFFFFFF&}11:42:08 PM" in ass
  assert "Dialogue: 0,0:00:00.00,0:00:01.00,Speed,,0,0,0,,45{\\fs50} mph" in ass
  assert ass.count(",Speed,") == 4


def test_green_screen_overlay_one_frame_a_second(tmp_path):
  import pytest
  if ts._font_path() is None:
    pytest.skip("no font")
  from openpilot.selfdrive.blindspot.stitch import read_avi
  start = time.mktime(time.strptime('20261203234207', '%Y%m%d%H%M%S'))
  out = ts.write_overlay(tmp_path / 'drive_234207_overlay.avi', start, 3.2, [(start, 20.0)])
  (w, h, fps), frames = read_avi(out)
  assert (w, h, fps) == (1920, 1080, 1) and len(list(frames)) == 4
  assert not list(tmp_path.glob('*.partial'))
