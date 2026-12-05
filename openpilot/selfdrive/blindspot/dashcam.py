"""The dashcam's folders, on the USB card (its top level) or, without one, /data/media/0/dashcam:

  HD/Front/2026-12-04_08-39-39_front.mp4        1-minute HD videos, as the camera sent them (MJPEG in an .mp4)
  LowRes/Front/2026-12-04_08-39-39_front.mp4    the same minute, small: 480x270 (4:3 cameras 360x270), 15 fps, H.264
  Upload/Front/2026-12-04_08-39-39_front_5minute.mp4   five LowRes minutes joined, for Google Drive
  (Left, Right, Rear alike; a single unnamed camera counts as Front)

  qcamera/2026-12-04_08-39-39_qcamera_5minute.mp4     five minutes of the comma's own road camera (its qcamera.ts,
                                                      openpilot's small video), joined, with openpilot's data drawn
                                                      on (qcam_overlay.py); uploaded, and kept

Google Drive gets only these: Comma-Dashcam/Front/2026-12-04_08-39-39_front_5minute.mp4 (Left, Right, Rear) and
Comma-Dashcam/qcamera/2026-12-04_08-39-39_qcamera_5minute.mp4 (an .mp4, not openpilot's
.ts, so Google Drive and phones play it).

The recorder (blindspotd.py) writes each minute to a hidden working file in HD/<Camera>/
(.rec_<camera>_<boot>_<monotonic ms>_<wall s>.avi). smalld.py, all the time it runs, turns finished ones into the HD
and LowRes videos, joins every five LowRes minutes into an Upload video and, while the comma is online, uploads
those. When you park, `python -m openpilot.selfdrive.blindspot.dashcam finish <folder>` does the rest of the drive
(the last minute, a shorter last Upload video), uploads it if online, and puts the card away.

Names are the minute's real start. After a reboot the comma's clock can be weeks off until GPS or the internet sets
it, so a working file is named with the boot and the monotonic clock, and named for real once the time is known
(CLOCK_PATH, written by smalld.py from GPS or internet time; or the system clock once it's synchronized).
"""
import argparse
import fcntl
import json
import os
import re
import shutil
import subprocess
import time
from fractions import Fraction
from pathlib import Path

from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.blindspot import audio, storage
from openpilot.selfdrive.blindspot.avi import read_avi

INTERNAL_ROOT = storage.INTERNAL_DIR  # /data/media/0/dashcam
OLD_DIRS = (Path('/data/media/0/blindspot'),)  # the old rec_... layout, removed (and the card's blindspot/)
HD, LOWRES, UPLOAD = 'HD', 'LowRes', 'Upload'
QCAM = 'qcamera'
REALDATA = Path('/data/media/0/realdata')  # openpilot's own drive segments: <route>--<n>/qcamera.ts, a minute each
QCAM_DONE_S = 90.0  # a segment's qcamera.ts untouched this long is finished (the newest one is being written)
QCAM_RE = re.compile(r'^(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})_qcamera_5minute(?:_\d+)?\.mp4$')
QCAM_TS_RE = re.compile(r'^(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})_qcamera_5minute(?:_\d+)?\.ts$')  # made before: .mp4 now
MP4_OPTIONS = {'movflags': '+faststart'}  # the index at the front: Google Drive and phones start playing right away
CAM_DIRS = {'front': 'Front', 'left': 'Left', 'right': 'Right', 'rear': 'Rear'}
REMOTE_FOLDER = 'Comma-Dashcam'
CHUNK = 5  # minutes per Upload video
GAP_S = 90.0  # minutes further apart than this aren't joined (a stop, a restart): the Upload video ends there
MINUTE_MAX_S = 65.0  # the sound taken for a minute: its video is 60 s (cut to the picture's length)
ACTIVE_S = 20.0  # a working file written to this recently is still being recorded
LOCK_PATH = '/dev/shm/dashcam.lock'
CLOCK_PATH = '/dev/shm/dashcam_clock.json'  # {'boot': ..., 'offset': wall - monotonic}, from smalld.py
SYNCED_FLAG = Path('/run/systemd/timesync/synchronized')
STATUS_PATH = '/dev/shm/blindspot_stitch.json'  # the screen's "Saving video" pill (blindspot_indicator.py)
RUNNING_PATH = '/dev/shm/dashcam_finish.pid'
UPLOADING_PATH = '/dev/shm/dashcam_uploading.json'  # while a video goes up to Google Drive: the screen's upload icon
JOINED = '.joined'  # in Upload/<Camera>/: the LowRes minutes already in an Upload video
UPLOADED = '.uploaded'  # in Upload/<Camera>/: the Upload videos already in Google Drive
WORK_RE = re.compile(r'^\.rec_([a-z]+)_([0-9a-f]{8})_(\d+)_(\d+)\.avi$')
STAMP = '%Y-%m-%d_%H-%M-%S'
MINUTE_RE = re.compile(r'^(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})_([a-z]+)(?:_\d+)?\.(mp4|avi)$')
UPLOAD_RE = re.compile(r'^(\d{4}-\d{2}-\d{2}_\d{2}-\d{2}-\d{2})_([a-z]+)_5minute(?:_\d+)?\.mp4$')


# ---------------------------------------------------------------- where and what

def cam_key(role: str | None) -> str:
  return role if role in CAM_DIRS else 'front'


def cam_dir(role: str | None) -> str:
  return CAM_DIRS[cam_key(role)]


def boot_id() -> str:
  try:
    return Path('/proc/sys/kernel/random/boot_id').read_text().strip().replace('-', '')[:8]
  except OSError:
    return '00000000'


def work_path(root: Path, role: str | None, mono: float, wall: float) -> Path:
  """Where the recorder writes this minute until it's named for real."""
  d = root / HD / cam_dir(role)
  d.mkdir(parents=True, exist_ok=True)
  return d / f".rec_{cam_key(role)}_{boot_id()}_{int(mono * 1000)}_{int(wall)}.avi"


def roots(card_mounted: bool | None = None) -> list[Path]:
  """The card (if mounted), then the comma's own storage."""
  mounted = storage.is_mounted() if card_mounted is None else card_mounted
  out = [storage.MOUNT_POINT] if mounted else []
  return out + [INTERNAL_ROOT]


def stamp(wall: float) -> str:
  return time.strftime(STAMP, time.localtime(wall))


def parse_stamp(s: str) -> float:
  return time.mktime(time.strptime(s, STAMP))


def remove_old_layout(card_mounted: bool | None = None) -> list[Path]:
  """The old rec_... folders (blindspot/ on the card and on the comma): deleted, as asked. Returns what went."""
  mounted = storage.is_mounted() if card_mounted is None else card_mounted
  gone = []
  for d in list(OLD_DIRS) + ([storage.MOUNT_POINT / 'blindspot'] if mounted else []):
    if d.is_dir():
      shutil.rmtree(d, ignore_errors=True)
      gone.append(d)
  return gone


# ---------------------------------------------------------------- the time

def write_clock(offset: float, path: str = CLOCK_PATH) -> None:
  try:
    tmp = f"{path}.tmp"
    with open(tmp, 'w') as f:
      json.dump({'boot': boot_id(), 'offset': offset}, f)
    os.replace(tmp, path)
  except OSError:
    pass


def clock_offset(path: str = CLOCK_PATH, synced_flag: Path = SYNCED_FLAG) -> float | None:
  """wall - monotonic for this boot, once the time is known: smalld's GPS or internet time, or the system clock
  once systemd has synchronized it. None until then."""
  try:
    with open(path) as f:
      d = json.load(f)
    if d.get('boot') == boot_id():
      return float(d['offset'])
  except (OSError, ValueError, KeyError, TypeError):
    pass
  if synced_flag.exists():
    return time.time() - time.monotonic()  # noqa: TID251  (the time of day, by design)
  return None


def minute_start(work: Path, offset: float | None, final: bool) -> float | None:
  """When this working file's minute started (wall clock), or None if that isn't known yet."""
  m = WORK_RE.match(work.name)
  if not m:
    return None
  _, boot, mono_ms, wall = m.groups()
  if boot == boot_id():
    if offset is not None:
      return int(mono_ms) / 1000 + offset
    return float(wall) if final else None  # the drive is over and the time never came: the clock as it was
  return float(wall)  # from before a reboot: its own clock is all there is


# ---------------------------------------------------------------- the videos

def _av():
  from openpilot.selfdrive.blindspot import small
  return small._av()


def hd_mp4(avi: Path, out: Path, sound: bytes | None = None) -> None:
  """The camera's JPEGs, as they are, in an .mp4 (plays in more players than .avi). Read straight from the file,
  so a minute cut off by a power loss (no index) converts too. sound: the mic's for this minute (audio.py)."""
  from openpilot.selfdrive.blindspot import audio
  av = _av()
  (w, h, fps), frames = read_avi(avi)
  tmp = out.with_name(out.name + '.part')
  tb = Fraction(1, 1000)
  c = av.open(str(tmp), 'w', format='mp4')
  try:
    s = c.add_stream('mjpeg', rate=max(1, round(fps)))
    s.width, s.height, s.pix_fmt, s.time_base = w, h, 'yuvj420p', tb
    snd = audio.Sound(av, c, sound) if sound else None
    n = -1
    for n, jpg in enumerate(frames):
      p = av.Packet(jpg)
      p.pts = p.dts = round(n * 1000 / fps)
      p.time_base, p.stream, p.is_keyframe = tb, s, True
      c.mux(p)
      if snd:
        snd.until(n / fps)
    if snd:
      snd.close((n + 1) / fps)
  finally:
    c.close()
  os.replace(tmp, out)


def join_mp4(parts: list[Path], out: Path) -> None:
  """Videos (LowRes .mp4 minutes, or openpilot's qcamera.ts) one after another in one .mp4, without re-encoding.
  Their sound too, when the first has a track (a minute without one is silent)."""
  av = _av()
  tmp = out.with_name(out.name + '.part')
  o = av.open(str(tmp), 'w', format='mp4', options=dict(MP4_OPTIONS))
  try:
    ov = oa = None
    shift = 0.0  # seconds: where this part starts in the joined video
    last_a = None  # the sound's last dts written (in its time base): never backwards
    for part in parts:
      with av.open(str(part)) as i:
        iv = i.streams.video[0]
        base = next((p.dts for p in i.demux(iv) if p.dts is not None), None)  # each part from 0: an .ts starts its
        if base is None:                                                      # clock wherever the camera was
          continue
      with av.open(str(part)) as i:
        iv = i.streams.video[0]
        ia = i.streams.audio[0] if i.streams.audio else None
        if ov is None:
          ov = o.add_stream_from_template(iv)
          ov.time_base = iv.time_base
          if ia is not None:
            oa = o.add_stream_from_template(ia)
            oa.time_base = ia.time_base
        base_s = float(base * iv.time_base)
        end = shift
        for p in i.demux(*([iv] + ([ia] if ia is not None and oa is not None else []))):
          if p.dts is None:
            continue
          tb = p.stream.time_base
          off = round((shift - base_s) / tb)
          pts = (p.pts if p.pts is not None else p.dts) + off
          dts = p.dts + off
          if p.stream.type == 'video':
            end = max(end, float((pts + (p.duration or 0)) * tb))
            p.pts, p.dts, p.time_base, p.stream = pts, dts, tb, ov
          else:
            if last_a is not None and dts <= last_a:
              continue  # the sound runs a hair past the picture: the overlap dropped
            last_a = dts
            p.pts, p.dts, p.time_base, p.stream = pts, dts, tb, oa
          o.mux(p)
        shift = end
  finally:
    o.close()
  os.replace(tmp, out)


def _unique(path: Path) -> Path:
  if not path.exists():
    return path
  for n in range(2, 100):
    p = path.with_name(f"{path.stem}_{n}{path.suffix}")
    if not p.exists():
      return p
  return path


def convert(root: Path, offset: float | None, final: bool = False, now: float | None = None, encode=None,
            mic: bool = True) -> list[Path]:
  """Finished working files -> HD and LowRes minutes. The one still being written (and, before the time is known,
  this boot's) wait. Returns the LowRes minutes made."""
  from openpilot.selfdrive.blindspot import small
  encode = encode or small.encode
  now = time.time() if now is None else now  # noqa: TID251  (file times are wall clock)
  made = []
  for d in sorted((root / HD).glob('*')) if (root / HD).is_dir() else []:
    for work in sorted(d.glob('.rec_*.avi')):
      m = WORK_RE.match(work.name)
      if not m:
        continue
      try:
        if not final and now - work.stat().st_mtime < ACTIVE_S:
          continue  # still being recorded
      except OSError:
        continue
      start = minute_start(work, offset, final)
      if start is None:
        continue
      cam = m.group(1)
      sound = _sound(d, m, mic) if cam == 'front' else None
      name = f"{stamp(start)}_{cam}.mp4"
      low = _unique(root / LOWRES / d.name / name)
      hd = _unique(d / name)
      low.parent.mkdir(parents=True, exist_ok=True)
      try:
        if encode([work], low, sound=sound):
          made.append(low)
      except Exception as e:
        cloudlog.warning(f"dashcam: {name}: low-res not made: {e}")
        low.with_name(low.name + '.part').unlink(missing_ok=True)
      try:
        hd_mp4(work, hd, sound)
        work.unlink()
      except Exception as e:  # no PyAV, or a file too broken: keep the camera's own .avi, under its real name
        cloudlog.warning(f"dashcam: {name}: kept as .avi ({e})")
        hd.with_name(hd.name + '.part').unlink(missing_ok=True)
        os.replace(work, _unique(hd.with_suffix('.avi')))
    if mic:
      audio.done_with(d, now)
  return made


def _sound(d: Path, m: re.Match, mic: bool) -> bytes | None:
  """The front minute's stretch of the mic's recording (audio.py), or None."""
  if not mic:
    return None
  _, boot, mono_ms, _ = m.groups()
  try:
    return audio.pcm(d, boot, int(mono_ms) / 1000, MINUTE_MAX_S)
  except OSError:
    return None


def _read_list(p: Path) -> set[str]:
  try:
    return set(p.read_text().split())
  except OSError:
    return set()


def _add_to_list(p: Path, names: list[str]) -> None:
  with open(p, 'a') as f:
    f.write(''.join(n + '\n' for n in names))


def groups(names: list[str], recording: bool, now: float | None = None) -> list[list[str]]:
  """LowRes minutes (sorted names) into Upload videos: five in a row each; a gap between them, or the end of
  recording, ends one early. While that camera is still recording, the last group always waits for its five: the
  LowRes minutes lag behind the recording (made one after another), and closing it on a timer sent up 1-minute
  videos."""
  out, cur, prev = [], [], None
  for n in names:
    t = parse_stamp(MINUTE_RE.match(n).group(1))
    if cur and (prev is None or t - prev > GAP_S):
      out.append(cur)
      cur = []
    cur.append(n)
    prev = t
    if len(cur) == CHUNK:
      out.append(cur)
      cur, prev = [], None
  if cur and not recording:
    out.append(cur)
  return out


def join_ready(root: Path, final: bool = False, now: float | None = None) -> list[Path]:
  """Upload videos for each camera's LowRes minutes not joined yet; returns those made."""
  made = []
  low_root = root / LOWRES
  for d in sorted(low_root.glob('*')) if low_root.is_dir() else []:
    up = root / UPLOAD / d.name
    joined = _read_list(up / JOINED)
    names = sorted(p.name for p in d.glob('*.mp4') if MINUTE_RE.match(p.name) and p.name not in joined)
    recording = not final and any((root / HD / d.name).glob('.rec_*.avi'))
    for g in groups(names, recording, now):
      m = MINUTE_RE.match(g[0])
      out = _unique(up / f"{m.group(1)}_{m.group(2)}_5minute.mp4")
      up.mkdir(parents=True, exist_ok=True)
      try:
        join_mp4([d / n for n in g], out)
      except Exception as e:
        cloudlog.warning(f"dashcam: {out.name} not made: {e}")
        out.with_name(out.name + '.part').unlink(missing_ok=True)
        continue
      _add_to_list(up / JOINED, g)
      made.append(out)
  return made


def qcam_segments(realdata: Path = REALDATA) -> dict[str, list[tuple[int, Path]]]:
  """openpilot's segments with a qcamera.ts, by route, in order: {route: [(n, <route>--<n>/qcamera.ts), ...]}."""
  out: dict[str, list[tuple[int, Path]]] = {}
  for d in realdata.iterdir() if realdata.is_dir() else []:
    route, _, n = d.name.rpartition('--')
    q = d / 'qcamera.ts'
    if route and n.isdigit() and q.is_file():
      out.setdefault(route, []).append((int(n), q))
  return {r: sorted(v) for r, v in out.items()}


def _qcam_overlay(group: list[tuple[int, Path]], out: Path) -> bool:
  try:
    from openpilot.selfdrive.blindspot import qcam_overlay
    return qcam_overlay.render([(q, qcam_overlay.read_qlog(q.parent)) for _, q in group], out)
  except Exception as e:
    cloudlog.warning(f"dashcam: {out.name}: no overlay ({e})")
    out.with_name(out.name + '.part').unlink(missing_ok=True)
    return False


def qcam_join(root: Path, realdata: Path = REALDATA, now: float | None = None, overlay: bool = True,
              hot: bool = False, clock_known: bool = True) -> list[Path]:
  """Every five minutes in a row of the comma's own qcamera.ts -> qcamera/<start>_qcamera_5minute.mp4 (with the
  overlay; without one, the minutes copied into the .mp4 as they are). The minute being written waits; when the
  route has ended (its newest minute untouched QCAM_DONE_S), a shorter last one is made. openpilot's own files aren't touched."""
  now = time.time() if now is None else now  # noqa: TID251  (file times are wall clock)
  if overlay and hot:
    return []  # drawing the overlay re-encodes: wait for the comma to cool
  if not clock_known:
    return []  # right after a reboot the clock can be weeks off: the "since" mark and the names would be wrong
  out_dir = root / QCAM
  out_dir.mkdir(parents=True, exist_ok=True)
  since_file = out_dir / '.since'  # drives from before this was turned on aren't sent (a big upload on a hotspot)
  if not since_file.exists():
    since_file.write_text(f"{now:.0f}\n")
  try:
    since = float(since_file.read_text())
  except (OSError, ValueError):
    since = now
  done = _read_list(out_dir / JOINED)
  made = []
  for route, segs in qcam_segments(realdata).items():
    try:
      ages = {n: now - q.stat().st_mtime for n, q in segs}
    except OSError:
      continue
    segs = [(n, q) for n, q in segs if now - ages[n] >= since]
    if not segs:
      continue
    newest = segs[-1][0]
    finished = [(n, q) for n, q in segs if n != newest or ages[n] > QCAM_DONE_S]
    route_over = ages[newest] > QCAM_DONE_S
    groups_, cur = [], []
    for n, q in finished:
      key = f"{route}--{n}"
      if key in done:
        continue
      if cur and n != int(cur[-1][0]) + 1:
        groups_.append(cur)
        cur = []
      cur.append((n, q))
      if len(cur) == CHUNK:
        groups_.append(cur)
        cur = []
    if cur and route_over:
      groups_.append(cur)
    for g in groups_:
      first = g[0][1]
      try:
        start = first.stat().st_mtime - 60  # the file is written to the end of its minute
      except OSError:
        continue
      out = _unique(out_dir / f"{stamp(start)}_qcamera_5minute.mp4")
      tmp = out.with_name(out.name + '.part')
      try:
        if not (overlay and _qcam_overlay(g, out)):  # openpilot's data drawn on (qcam_overlay.py), else plain
          join_mp4([q for _, q in g], out)
      except Exception as e:  # openpilot deleted a segment meanwhile, or the card dropped out
        cloudlog.warning(f"dashcam: {out.name} not made: {e}")
        tmp.unlink(missing_ok=True)
        continue
      _add_to_list(out_dir / JOINED, [f"{route}--{n}" for n, _ in g])
      made.append(out)
  return made


def qcam_ts_to_mp4(root: Path) -> list[Path]:
  """qcamera videos made as .ts before (Google Drive can't play those): copied into an .mp4 of the same name, the .ts
  removed. No re-encoding, a few seconds each. The .mp4 is then uploaded like a new one."""
  q = root / QCAM
  made = []
  for ts in sorted(q.glob('*.ts')) if q.is_dir() else []:
    if not QCAM_TS_RE.match(ts.name):
      continue
    out = ts.with_suffix('.mp4')
    try:
      if not out.exists():
        join_mp4([ts], out)
      ts.unlink()
      made.append(out)
    except Exception as e:
      cloudlog.warning(f"dashcam: {ts.name} not made into an .mp4: {e}")
      out.with_name(out.name + '.part').unlink(missing_ok=True)
  return made


def waiting_uploads(root: Path) -> list[Path]:
  out = []
  up_root = root / UPLOAD
  for d in sorted(up_root.glob('*')) if up_root.is_dir() else []:
    done = _read_list(d / UPLOADED)
    out += [p for p in sorted(d.glob('*.mp4')) if UPLOAD_RE.match(p.name) and p.name not in done]
  q = root / QCAM
  if q.is_dir():
    done = _read_list(q / UPLOADED)
    out += [p for p in sorted(q.glob('*.mp4')) if QCAM_RE.match(p.name) and p.name not in done]
  return sorted(out, key=lambda p: p.name)


def _uploading(name: str | None, path: str = None) -> None:
  """Tell the screen a video is going up (name), or that it's done (None)."""
  path = path or UPLOADING_PATH
  try:
    if name is None:
      os.unlink(path)
      return
    tmp = f"{path}.{os.getpid()}.tmp"
    with open(tmp, 'w') as f:
      json.dump({'file': name, 'pid': os.getpid(), 'time': time.monotonic()}, f)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
  except OSError:
    pass


def upload_waiting(root: Path, run=None) -> int | None:
  """Each Upload video not in Google Drive yet -> Comma-Dashcam/<Camera>/. Stops at the first failure (no internet
  after all). Returns how many went up (None: nothing waiting)."""
  from openpilot.selfdrive.blindspot import upload
  todo = waiting_uploads(root)
  if not todo:
    return None

  def default_run(cmd: list[str]) -> int:
    try:
      p = subprocess.run(cmd, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.PIPE, timeout=600)
    except subprocess.TimeoutExpired:
      return 1
    if p.returncode:
      cloudlog.warning(f"dashcam: rclone: {p.stderr.decode(errors='replace')[-300:]}")
    return p.returncode
  run = run or default_run
  done = 0
  for p in todo:
    dest = f"{upload.REMOTE}:{REMOTE_FOLDER}/{p.parent.name}/{p.name}"
    cmd = [str(upload.RCLONE), 'copyto', str(p), dest, '--contimeout', '15s', '--timeout', '60s'] + upload._rclone_opts(upload.CONFIG)
    _uploading(p.name)
    try:
      failed = run(cmd)
    finally:
      _uploading(None)
    if failed:
      break
    _add_to_list(p.parent / UPLOADED, [p.name])  # kept on the card too (deleted only when it fills up)
    done += 1
  return done


def trim(root: Path, on_card: bool, is_full=None) -> list[Path]:
  """Card 90% full / the comma under 15 GB free: delete the oldest minutes (HD, LowRes and Upload alike) until not."""
  is_full = is_full or (lambda: storage.is_full(root, on_card))
  files = []
  for top in (HD, LOWRES, UPLOAD):
    for d in (root / top).glob('*') if (root / top).is_dir() else []:
      files += [p for p in d.iterdir() if MINUTE_RE.match(p.name) or UPLOAD_RE.match(p.name)]
  if (root / QCAM).is_dir():
    files += [p for p in (root / QCAM).iterdir() if QCAM_RE.match(p.name)]
  files.sort(key=lambda p: p.name)
  gone = []
  for p in files:
    if not is_full():
      break
    try:
      p.unlink()
      gone.append(p)
    except OSError:
      pass
  return gone


def process(root: Path, offset: float | None, final: bool = False, online: bool = False, hot: bool = False,
            configured: bool = False) -> tuple[int, int | None]:
  """One pass over a folder: convert, join, upload (online). One at a time (smalld, the finish at park)."""
  with open(LOCK_PATH, 'w') as lock:
    fcntl.flock(lock, fcntl.LOCK_EX)
    made = 0 if (hot and not final) else len(convert(root, offset, final))
    join_ready(root, final)
    if root == roots()[0]:  # the comma's own qcamera: into one place only (the card if there is one)
      qcam_ts_to_mp4(root)
      qcam_join(root, hot=hot and not final, clock_known=offset is not None or final)
    sent = upload_waiting(root) if (online and configured) else None
    return made, sent


# ---------------------------------------------------------------- the end of a drive

def write_status(state: str, card: bool, card_removable: bool = False, path: str = STATUS_PATH) -> None:
  """saving / saved / failed, for the screen. 'time' is CLOCK_MONOTONIC, shared by all processes."""
  data = {'state': state, 'time': time.monotonic(), 'done': 0, 'total': 0, 'card': card, 'card_removable': card_removable}
  tmp = f"{path}.{os.getpid()}.tmp"
  try:
    with open(tmp, 'w') as f:
      json.dump(data, f)
    os.chmod(tmp, 0o644)
    os.replace(tmp, path)
  except OSError:
    pass


def finish_running(pid_path: str = RUNNING_PATH) -> bool:
  try:
    os.kill(int(Path(pid_path).read_text()), 0)
    return True
  except (OSError, ValueError):
    return False


def finish(root: Path, unmount: bool) -> None:
  """The drive's last minutes (the recorder has stopped): HD, LowRes, the last Upload video, uploaded if online; then
  the card is put away."""
  from openpilot.selfdrive.blindspot import small, upload
  Path(RUNNING_PATH).write_text(str(os.getpid()))
  card = unmount
  write_status('saving', card)
  try:
    online = small.enabled() and upload.configured() and small.internet()
    process(root, clock_offset(), final=True, online=online, configured=online)
    write_status('saved', card)
  except Exception as e:
    cloudlog.exception(f"dashcam: finishing the drive: {e}")
    write_status('failed', card)
  finally:
    if unmount:
      storage.unmount_card()
      write_status('saved', card, card_removable=not storage.is_mounted())
    try:
      os.remove(RUNNING_PATH)
    except OSError:
      pass


def main() -> None:
  ap = argparse.ArgumentParser(description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
  ap.add_argument('action', choices=['finish'])
  ap.add_argument('root', type=Path)
  ap.add_argument('--unmount', action='store_true')
  args = ap.parse_args()
  try:
    os.nice(10)
  except OSError:
    pass
  finish(args.root, args.unmount)


if __name__ == '__main__':
  main()
