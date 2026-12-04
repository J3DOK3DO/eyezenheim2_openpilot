import numpy as np

from openpilot.selfdrive.blindspot import pedestrians as p


def test_letterbox_keeps_the_shape_and_ratio():
  x, r = p.letterbox(np.zeros((480, 640, 3), np.uint8))
  assert x.shape == (1, 3, 416, 416) and x.dtype == np.float32
  assert abs(r - 416 / 640) < 1e-6
  assert x[0, 0, 400, 0] == 114  # the padding below the picture


def test_decode_finds_a_person_and_merges_duplicates():
  out = np.zeros((3549, 85), np.float32)
  out[:, 2:4] = np.log(4.0)  # tiny boxes everywhere, scoring 0
  for i in (100, 101):  # two neighbouring stride-8 cells: one person, near the same spot
    out[i, 2:4] = np.log(8.0)  # 64 px boxes
    out[i, 4], out[i, 5 + 0] = 0.9, 0.9  # object, class person
  out[200, 4], out[200, 5 + 2] = 0.9, 0.9  # a car: not warned about
  found = p.decode(out, ratio=0.5)
  assert [(c, round(s, 2)) for c, s, _ in found] == [('person', 0.81)]
  x0, y0, x1, y1 = found[0][2]
  assert x1 - x0 == 128 and y1 - y0 == 128  # 64 px at the model's scale, x2 back in the picture
