"""Date, time and speed for a drive's videos, as subtitle files next to them: no re-encoding, so no battery cost.

While recording, blindspotd adds a line to speed.csv in the recording's folder every second the car is on:
`<wall clock time>,<speed m/s>`. After the drive, stitch.py writes, next to the joined videos:

  drive_<time>.ass   styled: day and date small and the time in the lower left, the speed big in the lower right
                     (VLC and mpv show it when it sits next to the video with the same name, or load it by hand)
  drive_<time>.srt   plain, one line, for video editors (CapCut, Premiere, DaVinci Resolve import it as captions)
  drive_<time>_overlay.avi  the same as a green-screen video for editors (Filmora: chroma key it over the cameras):
                     1 frame a second, so it's made in a few minutes per hour of driving (~1 MB a minute)

Each subtitle covers one second. Without speed.csv (sentry, parked) the speed is left out.
"""
import io
import time
from pathlib import Path

from openpilot.selfdrive.blindspot.avi import MjpegAviWriter

SPEED_FILE = 'speed.csv'
MPH = 2.23694  # per m/s
SPEED_MAX_GAP = 3.0  # s: no speed reading within this of a second: show none rather than a stale one
OVERLAY_SIZE = (1920, 1080)
GREEN = (0, 177, 64)  # the usual chroma-key green
FONTS = ('selfdrive/assets/fonts/Inter-Bold.ttf', '/usr/share/fonts/opentype/inter/Inter-Bold.otf',
         '/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf')


def log_speed(rec_dir: Path, wall: float, v_ego: float) -> None:
  """One reading, appended (a power cut loses at most the last line)."""
  try:
    with open(rec_dir / SPEED_FILE, 'a') as f:
      f.write(f"{wall:.1f},{v_ego:.2f}\n")
  except OSError:
    pass


def read_speeds(rec_dir: Path) -> list[tuple[float, float]]:
  out = []
  try:
    for line in (rec_dir / SPEED_FILE).read_text().splitlines():
      t, _, v = line.partition(',')
      try:
        out.append((float(t), float(v)))
      except ValueError:
        continue  # a line cut off by a power loss
  except OSError:
    pass
  return sorted(out)


def speed_at(speeds: list[tuple[float, float]], wall: float) -> float | None:
  """The reading nearest `wall` (m/s), or None if there's none close enough."""
  if not speeds:
    return None
  lo, hi = 0, len(speeds)
  while lo < hi:
    mid = (lo + hi) // 2
    if speeds[mid][0] < wall:
      lo = mid + 1
    else:
      hi = mid
  near = [speeds[i] for i in (lo - 1, lo) if 0 <= i < len(speeds)]
  t, v = min(near, key=lambda s: abs(s[0] - wall))
  return v if abs(t - wall) <= SPEED_MAX_GAP else None


def _stamp(s: float) -> tuple[str, str]:
  """(SRT, ASS) time for `s` seconds into the video."""
  h, rem = divmod(int(s), 3600)
  m, sec = divmod(rem, 60)
  return f"{h:02d}:{m:02d}:{sec:02d},000", f"{h}:{m:02d}:{sec:02d}.00"


def _clock(wall: float) -> tuple[str, str, str]:
  t = time.localtime(wall)
  return time.strftime('%A', t), time.strftime('%b %-d, %Y', t), time.strftime('%-I:%M:%S %p', t)


ASS_HEADER = """[Script Info]
ScriptType: v4.00+
PlayResX: 1920
PlayResY: 1080
WrapStyle: 2
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, \
ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Clock,Inter,44,&H00F0F0F0,&H00F0F0F0,&H00000000,&H80000000,1,0,0,0,100,100,0,0,1,3,1,1,50,50,40,1
Style: Speed,Inter,150,&H00FFFFFF,&H00FFFFFF,&H00000000,&H80000000,1,0,0,0,100,100,0,0,1,5,2,3,60,60,20,1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""


def subtitles(start_wall: float, duration: float, speeds: list[tuple[float, float]]) -> tuple[str, str]:
  """(SRT, ASS) text: one entry per second of video from start_wall."""
  srt, ass = [], [ASS_HEADER]
  for i in range(int(duration + 0.999)):
    wall = start_wall + i
    day, date, clock = _clock(wall)
    v = speed_at(speeds, wall)
    mph = None if v is None else round(v * MPH)
    (s0, a0), (s1, a1) = _stamp(i), _stamp(i + 1)
    line = f"{day[:3]} {date}  {clock}" + (f'   <font size="28"><b>{mph} mph</b></font>' if mph is not None else '')
    srt.append(f"{i + 1}\n{s0} --> {s1}\n{line}\n")
    ass.append(f"Dialogue: 0,{a0},{a1},Clock,,0,0,0,,{{\\fs28\\c&HC8C8C8&}}{day}, {date}\\N{{\\fs42\\c&HFFFFFF&}}{clock}\n")
    if mph is not None:
      ass.append(f"Dialogue: 0,{a0},{a1},Speed,,0,0,0,,{mph}{{\\fs50}} mph\n")
  return '\n'.join(srt), ''.join(ass)


def write_subtitles(video_base: Path, start_wall: float, duration: float, speeds: list[tuple[float, float]]) -> list[Path]:
  """video_base.srt and video_base.ass (video_base: drive_<time>, no extension). Returns them."""
  srt, ass = subtitles(start_wall, duration, speeds)
  out = []
  for ext, text in (('.srt', srt), ('.ass', ass)):
    p = video_base.with_name(video_base.name + ext)
    p.write_text(text)
    out.append(p)
  return out


def _font_path() -> str | None:
  root = Path(__file__).resolve().parents[2]
  for f in FONTS:
    p = Path(f) if f.startswith('/') else root / f
    try:
      if p.stat().st_size > 10_000:  # a real font, not a git LFS pointer
        return str(p)
    except OSError:
      continue
  return None


def write_overlay(path: Path, start_wall: float, duration: float, speeds: list[tuple[float, float]]) -> Path | None:
  """A green-screen video of the date, time and speed, one frame a second (MJPEG .avi, like the cameras'). None
  without a font to draw with."""
  from PIL import Image, ImageDraw, ImageFont
  font = _font_path()
  if font is None:
    return None
  f_day, f_clock, f_speed, f_unit = (ImageFont.truetype(font, n) for n in (38, 62, 220, 64))
  w, h = OVERLAY_SIZE
  base = Image.new('RGB', OVERLAY_SIZE, GREEN)
  tmp = path.with_name(path.name + '.partial')
  writer = MjpegAviWriter(tmp, w, h, 1)
  try:
    for i in range(int(duration + 0.999)):
      wall = start_wall + i
      day, date, clock = _clock(wall)
      v = speed_at(speeds, wall)
      im = base.copy()
      d = ImageDraw.Draw(im)
      text = {'fill': (255, 255, 255), 'stroke_fill': (0, 0, 0)}
      d.text((60, h - 160), f"{day}, {date}", font=f_day, stroke_width=3, **text)
      d.text((60, h - 115), clock, font=f_clock, stroke_width=3, **text)
      if v is not None:
        num = str(round(v * MPH))
        unit_w = d.textlength(' mph', font=f_unit)
        num_w = d.textlength(num, font=f_speed)
        x = w - 70 - unit_w - num_w
        d.text((x, h - 280), num, font=f_speed, stroke_width=7, **text)
        d.text((x + num_w, h - 125), ' mph', font=f_unit, stroke_width=4, **text)
      buf = io.BytesIO()
      im.save(buf, 'JPEG', quality=90)
      writer.write(buf.getvalue())
  finally:
    writer.close()
  tmp.replace(path)
  return path
