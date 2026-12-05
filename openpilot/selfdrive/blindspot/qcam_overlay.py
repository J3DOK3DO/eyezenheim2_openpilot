"""The comma's own road video (qcamera.ts) with openpilot's data drawn on it, for the dashcam's qcamera uploads
(dashcam.py), laid out like op-replay-clipper's ui-alt: the video on the left with the set speed, the speed, the
Experimental-mode mark and the alert ("Changing Lanes"); a telemetry panel on the right (steering target, applied,
delta and actual, the steering wheel turned to match, hands on the wheel, the driver's gas and brake, openpilot's
throttle and brake, acceleration); the time and the segment along the top.

The data comes from each segment's qlog (10 times a second), lined up with the video by the frames' own encode times
(qNarrowRoadEncodeIdx). It re-encodes the small video (526x330, 20 fps): about a minute of one CPU core per 5 minutes
of driving on the comma, at low priority. Without a readable qlog, or without PyAV, dashcam.py joins the plain video.
"""
import bisect
import math
import time
from dataclasses import dataclass, field
from fractions import Fraction
from functools import lru_cache
from pathlib import Path

from PIL import Image, ImageDraw, ImageFont

FONTS = Path(__file__).resolve().parents[1] / 'assets' / 'fonts'
FPS = 20
PANEL_W = 300
HEADER_H = 34
MS_TO_MPH = 2.23694
CODEC_OPTIONS = {'preset': 'ultrafast', 'crf': '26', 'maxrate': '700k', 'bufsize': '1400k'}  # ultrafast: the encode is most of the work
WHITE, GREY, BLUE, ORANGE, GREEN, RED = (255, 255, 255), (160, 165, 175), (110, 180, 255), (255, 140, 60), (60, 200, 100), (230, 70, 60)
BG, PANEL_BG = (8, 10, 16), (16, 20, 30)


@dataclass
class Sample:
  """openpilot at one moment (what's drawn)."""
  v_ego: float = 0.0  # m/s
  v_cruise: float = 0.0  # km/h (255 or 0: not set)
  steer_actual: float = 0.0
  steer_target: float | None = None
  steer_applied: float | None = None  # degrees (angle cars) ...
  torque: float | None = None  # ... or the steering torque, -1..1 (torque cars, like the Accord)
  steering_pressed: bool = False
  gas: bool = False
  brake: bool = False
  accel_cmd: float = 0.0
  a_ego: float = 0.0
  a_target: float | None = None
  lat_active: bool = False
  long_active: bool = False
  alert: str = ''
  experimental: bool = False
  wall: float | None = None  # the time of day, if known


@dataclass
class Track:
  """One segment's data: samples by monotonic time, and each video frame's time."""
  times: list[int] = field(default_factory=list)
  samples: list[Sample] = field(default_factory=list)
  frame_times: list[int] = field(default_factory=list)
  name: str = ''

  def at(self, t: int) -> Sample:
    i = bisect.bisect_right(self.times, t) - 1
    return self.samples[max(i, 0)] if self.samples else Sample()


def read_track(msgs, name: str = '') -> Track:
  """Messages of one segment (a LogReader, or anything with which()/logMonoTime) -> Track. A sample is taken every
  carState (10 a second in a qlog) with the latest of everything else."""
  tr = Track(name=name)
  cur = Sample()
  wall_offset = None
  frames: list[tuple[int, int]] = []
  for m in msgs:
    w = m.which()
    t = m.logMonoTime
    if w == 'carState':
      cs = m.carState
      cur.v_ego, cur.steer_actual, cur.a_ego = cs.vEgo, cs.steeringAngleDeg, cs.aEgo
      cur.v_cruise = getattr(cs, 'vCruise', 0.0) or cs.cruiseState.speed * 3.6
      cur.steering_pressed, cur.gas, cur.brake = cs.steeringPressed, cs.gasPressed, cs.brakePressed
      s = Sample(**vars(cur))
      if wall_offset is not None:
        s.wall = t / 1e9 + wall_offset
      tr.times.append(t)
      tr.samples.append(s)
    elif w == 'carControl':
      cc = m.carControl
      cur.accel_cmd, cur.lat_active, cur.long_active = cc.actuators.accel, cc.latActive, cc.longActive
      cur.torque = cc.actuators.torque
    elif w == 'carOutput':
      a = m.carOutput.actuatorsOutput.steeringAngleDeg
      cur.steer_applied = a if a else None
    elif w == 'controlsState':
      lat = m.controlsState.lateralControlState
      st = getattr(lat, lat.which(), None)
      cur.steer_target = getattr(st, 'steeringAngleDesiredDeg', None) if st is not None else None
    elif w == 'longitudinalPlan':
      cur.a_target = m.longitudinalPlan.aTarget
    elif w == 'selfdriveState':
      sd = m.selfdriveState
      cur.alert, cur.experimental = sd.alertText1, sd.experimentalMode
    elif w == 'clocks':
      wall_offset = m.clocks.wallTimeNanos / 1e9 - t / 1e9
    elif w in ('qNarrowRoadEncodeIdx', 'qRoadEncodeIdx'):
      e = getattr(m, w)
      frames.append((e.frameId, e.timestampEof or t))
  tr.frame_times = [ts for _, ts in sorted(frames)]
  return tr


def read_qlog(segment_dir: Path) -> Track | None:
  for name in ('qlog.zst', 'qlog'):
    q = segment_dir / name
    if q.is_file():
      try:
        from openpilot.tools.lib.logreader import LogReader
        return read_track(LogReader(str(q)), segment_dir.name)
      except Exception:
        return None
  return None


@lru_cache(maxsize=16)
def font(size: int, weight: str = 'Bold') -> ImageFont.FreeTypeFont:
  bold = weight in ('Bold', 'SemiBold', 'ExtraBold', 'Black')
  for path in (FONTS / f'Inter-{weight}.ttf', Path('/usr/share/fonts/truetype/dejavu') / ('DejaVuSans-Bold.ttf' if bold else 'DejaVuSans.ttf')):
    try:
      return ImageFont.truetype(str(path), size)
    except OSError:
      continue
  return ImageFont.load_default(size)


def _text_c(d: ImageDraw.ImageDraw, xy, text, f, fill):
  w = d.textlength(text, font=f)
  d.text((xy[0] - w / 2, xy[1]), text, font=f, fill=fill)


def _deg(v: float | None) -> str:
  return '--' if v is None else f"{v:+.1f} deg"


def video_overlay(size: tuple[int, int], s: Sample, metric: bool = False) -> Image.Image:
  """Set speed, speed, Experimental mark and alert, transparent, to go over the video."""
  w, h = size
  o = Image.new('RGBA', size, (0, 0, 0, 0))
  d = ImageDraw.Draw(o)
  k = 3.6 if metric else MS_TO_MPH
  # MAX box
  bw, bh = int(h * 0.2), int(h * 0.24)
  d.rounded_rectangle((10, 10, 10 + bw, 10 + bh), radius=10, fill=(20, 20, 24, 200), outline=(200, 200, 200, 140), width=2)
  _text_c(d, (10 + bw / 2, 14), 'MAX', font(int(bh * 0.22), 'SemiBold'), GREY)
  set_ok = 0 < s.v_cruise < 250
  set_v = (s.v_cruise if metric else s.v_cruise / 1.609344) if set_ok else None
  _text_c(d, (10 + bw / 2, 14 + bh * 0.3), f"{set_v:.0f}" if set_v is not None else '–', font(int(bh * 0.45)), WHITE)
  # speed
  _text_c(d, (w / 2, 6), f"{max(0.0, s.v_ego) * k:.0f}", font(int(h * 0.24)), WHITE)
  _text_c(d, (w / 2, 6 + h * 0.27), 'km/h' if metric else 'mph', font(int(h * 0.07), 'Medium'), (220, 220, 220))
  # Experimental mode: an atom, like openpilot's mark
  if s.experimental:
    r = int(h * 0.1)
    cx, cy = w - 14 - r, 12 + r
    d.ellipse((cx - r, cy - r, cx + r, cy + r), fill=(20, 20, 24, 210))
    for rot in (0, 60, 120):
      c, sn = math.cos(math.radians(rot)), math.sin(math.radians(rot))
      pts = [(cx + 0.78 * r * math.cos(u) * c - 0.3 * r * math.sin(u) * sn,
              cy + 0.78 * r * math.cos(u) * sn + 0.3 * r * math.sin(u) * c) for u in (i * math.pi / 18 for i in range(37))]
      d.line(pts, fill=ORANGE, width=2)
    d.ellipse((cx - 4, cy - 4, cx + 4, cy + 4), fill=RED)
  # alert
  if s.alert:
    f = font(int(h * 0.09))
    tw = d.textlength(s.alert, font=f)
    ah = int(h * 0.17)
    x0, x1 = max(8, w / 2 - tw / 2 - 30), min(w - 8, w / 2 + tw / 2 + 30)
    d.rounded_rectangle((x0, h - ah - 10, x1, h - 10), radius=10, fill=(24, 24, 26, 225))
    _text_c(d, (w / 2, h - ah - 10 + (ah - f.size) / 2 - 2), s.alert, f, WHITE)
  return o


def panel(height: int, s: Sample) -> Image.Image:
  """The telemetry panel on the right."""
  p = Image.new('RGB', (PANEL_W, height), PANEL_BG)
  d = ImageDraw.Draw(p)
  small, val = font(11, 'SemiBold'), font(15, 'Bold')
  d.text((14, 8), 'TELEMETRY', font=font(12, 'SemiBold'), fill=GREY)
  # the steering wheel, turned like the real one
  r = min(34, height // 9)
  cx, cy = PANEL_W // 2, 28 + r
  d.ellipse((cx - r, cy - r, cx + r, cy + r), outline=(60, 70, 90), width=4)
  d.ellipse((cx - r + 7, cy - r + 7, cx + r - 7, cy + r - 7), fill=WHITE)
  d.ellipse((cx - r * 0.35, cy - r * 0.35, cx + r * 0.35, cy + r * 0.35), fill=PANEL_BG)
  for spoke in (90, 210, 330):
    a = math.radians(spoke + s.steer_actual)  # openpilot's angle: + is left, counter-clockwise
    d.line((cx, cy, cx + math.cos(a) * (r - 8), cy - math.sin(a) * (r - 8)), fill=PANEL_BG, width=7)
  a = math.radians(90 + s.steer_actual)
  d.ellipse((cx + math.cos(a) * (r + 4) - 3, cy - math.sin(a) * (r + 4) - 3, cx + math.cos(a) * (r + 4) + 3,
             cy - math.sin(a) * (r + 4) + 3), fill=BLUE)
  y = cy + r + 10
  applied = _deg(s.steer_applied) if s.steer_applied is not None else ('--' if s.torque is None else f"{s.torque * 100:+.0f}% torque")
  delta = None if s.steer_target is None else s.steer_target - s.steer_actual
  rows = [('TARGET', _deg(s.steer_target), BLUE), ('APPLIED', applied, ORANGE), ('DELTA', _deg(delta), BLUE),
          ('ACTUAL', _deg(s.steer_actual), WHITE), ('HANDS', 'ON WHEEL' if s.steering_pressed else 'OFF', WHITE)]
  for label, v, col in rows:
    d.text((14, y + 2), label, font=small, fill=GREY)
    d.text((110, y), v, font=val, fill=col)
    y += 19
  y += 4
  d.text((14, y), 'DRIVER', font=small, fill=GREY)
  d.text((150, y), 'OPENPILOT', font=small, fill=GREY)
  y += 16
  thr = max(0.0, min(1.0, s.accel_cmd / 2.0)) if s.long_active else 0.0
  brk = max(0.0, min(1.0, -s.accel_cmd / 3.5)) if s.long_active else 0.0
  for label, on, op_label, frac, col in (('GAS', s.gas, 'THROTTLE', thr, GREEN), ('BRAKE', s.brake, 'BRAKE', brk, RED)):
    d.text((14, y), label, font=small, fill=GREY)
    d.text((14, y + 13), 'ON' if on else 'OFF', font=small, fill=WHITE if on else GREY)
    d.text((150, y), op_label, font=small, fill=GREY)
    d.text((PANEL_W - 46, y), f"{frac * 100:.0f}%", font=small, fill=WHITE)
    d.rectangle((150, y + 15, PANEL_W - 14, y + 21), fill=(45, 50, 62))
    d.rectangle((150, y + 15, 150 + (PANEL_W - 164) * frac, y + 21), fill=col)
    y += 30
  for i, (label, v) in enumerate((('A EGO', s.a_ego), ('A TARGET', s.a_target), ('CMD', s.accel_cmd))):
    x = 14 + i * 95
    d.text((x, y), label, font=small, fill=GREY)
    d.text((x, y + 13), '--' if v is None else f"{v:+.2f}", font=val, fill=WHITE)
  return p


def header(width: int, s: Sample, name: str, t_in: float) -> Image.Image:
  hd = Image.new('RGB', (width, HEADER_H), BG)
  d = ImageDraw.Draw(hd)
  clock = time.strftime('%H:%M:%S', time.localtime(s.wall)) if s.wall else '--:--:--'
  d.text((10, 7), f"{clock}  •  {t_in:.0f}s", font=font(16), fill=WHITE)
  f = font(12, 'Medium')
  tw = d.textlength(name, font=f)
  d.text((width - tw - 10, 10), name, font=f, fill=GREY)
  return hd


def _key(s: Sample) -> tuple:
  return tuple(round(v, 1) if isinstance(v, float) else v for k, v in vars(s).items() if k != 'wall')


def _alpha_regions(ov: Image.Image) -> list[tuple]:
  """The overlay's drawn parts as (y0, y1, x0, x1, rgb, alpha) blocks, so each frame blends only those pixels."""
  import numpy as np
  a = np.asarray(ov)
  alpha = a[:, :, 3]
  rows = np.flatnonzero(alpha.any(axis=1))
  out = []
  if rows.size == 0:
    return out
  breaks = np.flatnonzero(np.diff(rows) > 1)
  for seg in np.split(rows, breaks + 1):
    y0, y1 = int(seg[0]), int(seg[-1]) + 1
    cols = np.flatnonzero(alpha[y0:y1].any(axis=0))
    x0, x1 = int(cols[0]), int(cols[-1]) + 1
    al = alpha[y0:y1, x0:x1, None].astype(np.uint16)
    out.append((y0, y1, x0, x1, a[y0:y1, x0:x1, :3].astype(np.uint16) * al, al))
  return out


def render(parts: list[tuple[Path, Track | None]], out: Path, metric: bool = False) -> bool:
  """qcamera.ts files (with their segment's Track, or None) -> one video with the overlay, as an .mp4 (plays on Google Drive). The picture
  is blended with numpy and only where something is drawn; the header and panel are redrawn only when they change."""
  import numpy as np
  from openpilot.selfdrive.blindspot import small
  av = small._av()
  tmp = out.with_name(out.name + '.part')
  o = av.open(str(tmp), 'w', format='mp4', options={'movflags': '+faststart'})
  stream = None
  canvas = None
  n_out = 0
  cache: dict = {}
  try:
    for ts_path, track in parts:
      track = track or Track(name=ts_path.parent.name)
      with av.open(str(ts_path)) as i:
        vs = i.streams.video[0]
        vs.thread_type = 'AUTO'
        start = track.frame_times[0] if track.frame_times else (track.times[0] if track.times else 0)
        for n, frame in enumerate(i.decode(vs)):
          img = frame.to_ndarray(format='rgb24')
          vh, vw = img.shape[:2]
          if stream is None:
            W, H = (vw + PANEL_W + 1) // 2 * 2, (vh + HEADER_H + 1) // 2 * 2
            stream = o.add_stream('libx264', rate=FPS, options=dict(CODEC_OPTIONS))
            stream.width, stream.height, stream.pix_fmt = W, H, 'yuv420p'
            stream.codec_context.thread_count = 1
            canvas = np.zeros((H, W, 3), np.uint8)
            canvas[:] = BG
          t = track.frame_times[n] if n < len(track.frame_times) else start + int(n * 1e9 / FPS)
          s = track.at(t)
          k = _key(s)
          if cache.get('key') != k:  # redrawn only when what's shown changes (10 times a second at most)
            cache.update(key=k, regions=_alpha_regions(video_overlay((vw, vh), s, metric)))
            canvas[HEADER_H:HEADER_H + vh, vw:vw + PANEL_W] = np.asarray(panel(vh, s))[:, :canvas.shape[1] - vw]
          hk = (int((t - start) / 1e9), int(s.wall) if s.wall else None, track.name)
          if cache.get('hkey') != hk:
            cache['hkey'] = hk
            canvas[:HEADER_H] = np.asarray(header(canvas.shape[1], s, track.name, (t - start) / 1e9))
          canvas[HEADER_H:HEADER_H + vh, :vw] = img
          for y0, y1, x0, x1, rgb_a, al in cache['regions']:
            view = canvas[HEADER_H + y0:HEADER_H + y1, x0:x1]
            view[:] = ((view.astype(np.uint16) * (255 - al) + rgb_a) // 255).astype(np.uint8)
          vf = av.VideoFrame.from_ndarray(canvas, format='rgb24')
          vf.pts, vf.time_base = n_out, Fraction(1, FPS)
          n_out += 1
          o.mux(stream.encode(vf))
    if stream is None:
      return False
    o.mux(stream.encode(None))
  finally:
    o.close()
  if stream is None:
    tmp.unlink(missing_ok=True)
    return False
  tmp.replace(out)
  return True
