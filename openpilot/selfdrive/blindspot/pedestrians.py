"""People (and bikes) in a camera's picture, for a "Pedestrian." warning at crossings: step 1, on recorded video.

A small detector, YOLOX-Nano (Apache 2.0, Megvii; 3.6 MB, 416x416, COCO classes), run with onnxruntime on the comma's
CPU a few times a second. It isn't in the repo (models are git LFS here): `setup` downloads it to /data/blindspot.

On the comma:
  pip install onnxruntime                                    (once)
  python -m openpilot.selfdrive.blindspot.pedestrians setup  (once: downloads the model)
  python -m openpilot.selfdrive.blindspot.pedestrians scan /data/media/0/blindspot_card/HD/Front/2026-12-04_08-39-39_front.mp4

`scan` checks two frames a second and prints when people or bikes are in view, saves a picture of each moment with
boxes drawn (next to the video, in pedestrians/), and how long a frame took, to tune it before it warns live.
A warning, never a brake; at night it misses people outside the headlights.
"""
import argparse
import io
import sys
import time
import urllib.request
from pathlib import Path

import numpy as np

MODEL_URL = 'https://github.com/Megvii-BaseDetection/YOLOX/releases/download/0.1.1rc0/yolox_nano.onnx'
MODEL_PATH = Path('/data/blindspot/yolox_nano.onnx')
SIZE = 416
CLASSES = {0: 'person', 1: 'bicycle', 3: 'motorcycle'}  # COCO ids worth a warning at a crossing
MIN_SCORE = 0.35
NMS_IOU = 0.45


def setup(path: Path = MODEL_PATH) -> Path:
  path.parent.mkdir(parents=True, exist_ok=True)
  if not path.exists():
    tmp = path.with_name(path.name + '.partial')
    urllib.request.urlretrieve(MODEL_URL, tmp)
    tmp.replace(path)
  return path


def letterbox(rgb: np.ndarray, size: int = SIZE) -> tuple[np.ndarray, float]:
  """YOLOX's input: the picture scaled to fit size x size (top-left), padded with 114, BGR, CHW float32."""
  from PIL import Image
  h, w = rgb.shape[:2]
  r = min(size / h, size / w)
  nw, nh = int(round(w * r)), int(round(h * r))
  img = np.asarray(Image.fromarray(rgb).resize((nw, nh), Image.BILINEAR))
  out = np.full((size, size, 3), 114, np.uint8)
  out[:nh, :nw] = img
  return np.ascontiguousarray(out[:, :, ::-1].transpose(2, 0, 1)[None]).astype(np.float32), r


def _grids(size: int = SIZE):
  grids, strides = [], []
  for s in (8, 16, 32):
    n = size // s
    yv, xv = np.meshgrid(np.arange(n), np.arange(n), indexing='ij')
    grids.append(np.stack((xv, yv), 2).reshape(-1, 2))
    strides.append(np.full((n * n, 1), s))
  return np.concatenate(grids).astype(np.float32), np.concatenate(strides).astype(np.float32)


GRID, STRIDE = _grids()


def decode(out: np.ndarray, ratio: float, min_score: float = MIN_SCORE) -> list[tuple[str, float, tuple[int, int, int, int]]]:
  """YOLOX's raw output (3549 x 85) -> [(class, score, (x0, y0, x1, y1) in the original picture)], people and bikes."""
  xy = (out[:, :2] + GRID) * STRIDE
  wh = np.exp(np.clip(out[:, 2:4], -10, 10)) * STRIDE
  scores = out[:, 4:5] * out[:, 5:]
  found = []
  for cid, name in CLASSES.items():
    s = scores[:, cid]
    keep = np.where(s >= min_score)[0]
    if not len(keep):
      continue
    boxes = np.concatenate((xy[keep] - wh[keep] / 2, xy[keep] + wh[keep] / 2), 1) / ratio
    for i in _nms(boxes, s[keep]):
      found.append((name, float(s[keep][i]), tuple(int(v) for v in boxes[i])))
  return found


def _nms(boxes: np.ndarray, scores: np.ndarray, iou: float = NMS_IOU) -> list[int]:
  order, keep = list(np.argsort(-scores)), []
  while order:
    i = order.pop(0)
    keep.append(i)
    rest = []
    for j in order:
      xx0, yy0 = max(boxes[i, 0], boxes[j, 0]), max(boxes[i, 1], boxes[j, 1])
      xx1, yy1 = min(boxes[i, 2], boxes[j, 2]), min(boxes[i, 3], boxes[j, 3])
      inter = max(0.0, xx1 - xx0) * max(0.0, yy1 - yy0)
      a = (boxes[i, 2] - boxes[i, 0]) * (boxes[i, 3] - boxes[i, 1]) + (boxes[j, 2] - boxes[j, 0]) * (boxes[j, 3] - boxes[j, 1])
      if inter / max(a - inter, 1e-6) < iou:
        rest.append(j)
    order = rest
  return keep


class Detector:
  def __init__(self, path: Path = MODEL_PATH, threads: int = 2):
    import onnxruntime as ort
    opts = ort.SessionOptions()
    opts.intra_op_num_threads = threads  # leave the comma's other cores to openpilot
    self.sess = ort.InferenceSession(str(path), opts, providers=['CPUExecutionProvider'])
    self.input = self.sess.get_inputs()[0].name

  def detect(self, rgb: np.ndarray, min_score: float = MIN_SCORE):
    x, r = letterbox(rgb)
    out = self.sess.run(None, {self.input: x})[0][0]
    return decode(out, r, min_score)


def draw(rgb: np.ndarray, found, path: Path) -> None:
  from PIL import Image, ImageDraw
  img = Image.fromarray(rgb)
  d = ImageDraw.Draw(img)
  for name, score, (x0, y0, x1, y1) in found:
    d.rectangle((x0, y0, x1, y1), outline=(255, 200, 0), width=3)
    d.text((x0 + 4, max(0, y0 - 14)), f"{name} {score:.2f}", fill=(255, 200, 0))
  img.save(path, quality=85)


def scan(video: Path, every: float = 0.5, out_dir: Path | None = None, model: Path = MODEL_PATH) -> list:
  from PIL import Image
  from openpilot.selfdrive.blindspot.avi import read_avi
  det = Detector(model)
  if video.suffix == '.mp4':  # the dashcam's HD minutes: the camera's JPEGs in an .mp4 (dashcam.py)
    from openpilot.selfdrive.blindspot import small
    c = small._av().open(str(video))
    st = c.streams.video[0]
    fps = float(st.average_rate or 30)
    frames = (bytes(pk) for pk in c.demux(st) if pk.size)
  else:
    (w, h, fps), frames = read_avi(video)
  step = max(1, round(fps * every))
  out_dir = out_dir or video.parent / 'pedestrians'
  out_dir.mkdir(parents=True, exist_ok=True)
  hits, times = [], []
  for n, jpeg in enumerate(frames):
    if n % step:
      continue
    rgb = np.asarray(Image.open(io.BytesIO(jpeg)).convert('RGB'))
    t0 = time.monotonic()
    found = det.detect(rgb)
    times.append(time.monotonic() - t0)
    if found:
      t = n / fps
      hits.append((t, found))
      draw(rgb, found, out_dir / f"{video.stem}_{int(t // 60):02d}m{t % 60:04.1f}s.jpg")
      print(f"{int(t // 60):02d}:{t % 60:04.1f}  " + ", ".join(f"{c} {s:.2f}" for c, s, _ in found))
  if times:
    ms = 1000 * sum(times) / len(times)
    print(f"{len(hits)} moments with people or bikes; {ms:.0f} ms a frame ({len(times)} checked); pictures in {out_dir}")
  return hits


def main(argv=None) -> int:
  ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  sub = ap.add_subparsers(dest='cmd', required=True)
  sub.add_parser('setup', help="download the model")
  sc = sub.add_parser('scan', help="find people and bikes in a recorded video")
  sc.add_argument('video', type=Path)
  sc.add_argument('--every', type=float, default=0.5, help="seconds between checked frames")
  sc.add_argument('--model', type=Path, default=MODEL_PATH)
  args = ap.parse_args(argv)
  if args.cmd == 'setup':
    print(f"model at {setup()}")
    return 0
  scan(args.video, args.every, model=args.model)
  return 0


if __name__ == '__main__':
  sys.exit(main())
