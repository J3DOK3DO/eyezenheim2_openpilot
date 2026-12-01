import io

import numpy as np
from PIL import Image

from openpilot.selfdrive.blindspot.glare import CELL, GRID, BesideGlare, brightness, glare_says_car


def _night(fill=None):
  v = np.full((GRID[1], GRID[0]), 20, np.uint8)
  if fill:
    x0, y0, x1, y1 = (c // CELL for c in fill)
    v[y0:y1, x0:x1] = 255
  return v


def test_dark_empty_frame_sees_nothing():
  assert glare_says_car(_night()) is False


def test_daylight_is_unknown():
  assert glare_says_car(np.full((GRID[1], GRID[0]), 150, np.uint8)) is None


def test_big_glare_close_behind():
  assert glare_says_car(_night((240, 60, 480, 220))) is True   # 30x20 = 600 cells


def test_headlights_in_next_lane():
  assert glare_says_car(_night((400, 100, 480, 180))) is True  # 10x10 = 100 cells, outer part


def test_small_far_headlights_are_not_beside():
  assert glare_says_car(_night((250, 120, 290, 150))) is False


def test_own_car_flank_and_road_reflection_ignored():
  assert glare_says_car(_night((0, 0, 140, 480))) is False      # own car's shiny flank
  assert glare_says_car(_night((300, 260, 640, 480))) is False  # wet-road reflection below the horizon band


def test_right_camera_is_mirrored():
  v = _night((640 - 480, 100, 640 - 400, 180))
  assert glare_says_car(v, mirror=True) is True
  assert glare_says_car(_night((0, 0, 140, 480))[:, ::-1], mirror=True) is False


def test_smoothing_hold_and_stale():
  g, car, empty = BesideGlare(), _night((400, 100, 480, 180)), _night()
  for i in range(2):
    g.update(car, i * 0.1)
  assert g.beside(0.1) is False          # 2 of 5: not yet
  g.update(car, 0.2)
  assert g.beside(0.2) is True
  for i in range(3, 8):
    g.update(empty, i * 0.1)
  assert g.beside(0.7) is True           # 3 of 5 until 0.4 s, then held 1 s
  for i in range(8, 16):
    g.update(empty, i * 0.1)
  assert g.beside(1.5) is False
  assert g.beside(2.5) is None           # no result for > 0.5 s: unknown


def test_daylight_resets_to_unknown():
  g, day = BesideGlare(), np.full((GRID[1], GRID[0]), 150, np.uint8)
  for i in range(3):
    g.update(_night((400, 100, 480, 180)), i * 0.1)
  g.update(day, 0.3)
  assert g.beside(0.3) is True           # one bright frame doesn't make it day
  for i in range(4, 230):
    g.update(day, i * 0.1)
  assert g.beside(22.9) is None          # 20 s with no night frame: day, the detector's job


def test_glare_washing_out_a_night_frame_stays_night():
  g = BesideGlare()
  g.update(_night(), 0.0)
  washed = np.full((GRID[1], GRID[0]), 255, np.uint8)  # a car close behind, glare over everything
  for i in range(1, 4):
    g.update(washed, i * 0.1)
  assert g.beside(0.3) is True
  assert glare_says_car(washed) is None  # from that frame alone it can't tell it's night


def test_dark_asphalt_in_daylight_is_not_night():
  v = np.full((GRID[1], GRID[0]), 140, np.uint8)
  v[40:, :] = 70  # dark wet road in the lower third, still well above night darkness
  v[10:20, 50:70] = 255  # a white car beside you
  assert glare_says_car(v) is None


def test_decodes_camera_jpeg():
  buf = io.BytesIO()
  Image.new('RGB', (640, 480), (10, 10, 10)).save(buf, 'JPEG')
  v = brightness(buf.getvalue())
  assert v.shape == (GRID[1], GRID[0])
  assert brightness(b'not a jpeg') is None
