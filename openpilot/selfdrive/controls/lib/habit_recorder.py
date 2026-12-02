"""Record how YOU brake for stops on surface roads, so the stop assist can later be tuned to your habits.

For each stop you make yourself (openpilot's gas and brake off for the whole approach), one line of numbers goes into
HABITS_PATH (JSON lines, on the comma only): where you let off the gas, where you started slowing and braking, how hard
(on average, at the firmest, and in the last 5 mph), the slope, the speed, and whether it was a stop sign (the car's
camera saw one), a light (you waited first in line at least 5 s) or something else. No video.

Left out, because they aren't your normal habit:
- stops where openpilot was doing the gas and brake at any point in the last APPROACH_S (rescues of a late stop)
- stops behind a car (a lead within QUEUE_M when stopped)
- faster than SURFACE_MAX (freeway), or never faster than MIN_APPROACH_V (creeping, parking)

`python -m openpilot.selfdrive.controls.lib.habit_recorder` prints a summary; `--clear` deletes the file.
Runs in map_stopsd (RecordBrakingHabits on).
"""
import json
import math
import time
from collections import deque
from pathlib import Path

from openpilot.selfdrive.controls.lib import map_stops as ms

HABITS_PATH = ms.CACHE_DIR / 'braking_habits.jsonl'
MAX_LINES = 5000  # oldest dropped beyond this (~1 MB)
APPROACH_S = 25.0  # s of driving before the stop that are looked at
STOP_V = 0.3  # m/s
MOVE_V = 1.0  # m/s: moving off again
MIN_APPROACH_V = 6.0  # m/s (~13 mph)
SURFACE_MAX = 22.5  # m/s (~50 mph)
QUEUE_M = 15.0
DECEL_ON = -0.25  # m/s2: slowing
DECEL_GAP_S = 0.5  # s of not slowing that still counts as the same slowdown
LIGHT_WAIT_S = 5.0
MAX_WAIT_S = 120.0  # s: written by then even if still stopped
TAIL_V = 2.2  # m/s (~5 mph)
SIGN_WITHIN_S = 20.0


class Sample:
  __slots__ = ('t', 'v', 'a', 'brake', 'gas', 'op_long', 'odo', 'pitch')

  def __init__(self, t, v, a, brake, gas, op_long, odo, pitch):
    self.t, self.v, self.a, self.brake, self.gas, self.op_long, self.odo, self.pitch = t, v, a, brake, gas, op_long, odo, pitch


def analyze(samples: list[Sample], stop_i: int) -> dict | None:
  """The numbers for a stop at samples[stop_i] (the first sample below STOP_V), or None if it isn't one of yours."""
  s = samples[:stop_i + 1]
  if len(s) < 20:
    return None
  t_stop = s[-1].t
  window = [x for x in s if t_stop - x.t <= APPROACH_S]
  v_max = max(x.v for x in window)
  if v_max < MIN_APPROACH_V or v_max > SURFACE_MAX:
    return None
  if any(x.op_long for x in window):
    return None  # openpilot had the gas and brake: a late stop you rescued, or its own stop, not your habit
  # slowdown onset: walking back from the stop, the start of continuous slowing (gaps up to DECEL_GAP_S)
  k, last_slow = len(window) - 1, len(window) - 1
  while k > 0:
    if window[k].a < DECEL_ON:
      last_slow = k
    elif window[last_slow].t - window[k].t > DECEL_GAP_S:
      break
    k -= 1
  onset = window[last_slow]
  stop_odo = window[-1].odo
  brake = next((x for x in window[last_slow:] if x.brake), None)
  gas_off = None
  for i in range(len(window) - 1, 0, -1):
    if window[i - 1].gas and not window[i].gas:
      gas_off = window[i]
      break
  during = [x for x in window if x.t >= onset.t]
  tail = [x.a for x in during if x.v < TAIL_V]
  pitch = sum(x.pitch for x in during) / len(during)
  return {
    'v_max': round(v_max, 2),
    'onset_v': round(onset.v, 2), 'onset_m': round(stop_odo - onset.odo, 1), 'onset_s': round(t_stop - onset.t, 1),
    'brake_v': None if brake is None else round(brake.v, 2),
    'brake_m': None if brake is None else round(stop_odo - brake.odo, 1),
    'gas_off_v': None if gas_off is None else round(gas_off.v, 2),
    'gas_off_m': None if gas_off is None else round(stop_odo - gas_off.odo, 1),
    'mean_decel': round(-sum(x.a for x in during) / len(during), 2),
    'peak_decel': round(-min(x.a for x in during), 2),
    'tail_decel': None if not tail else round(-sum(tail) / len(tail), 2),
    'grade_pct': round(math.tan(pitch) * 100, 1),
  }


class HabitRecorder:
  """Fed the car's state ~10x a second; record() is called with a finished stop's numbers."""

  def __init__(self, record):
    self.record = record  # callable(dict)
    self.buf: deque[Sample] = deque()
    self.odo = 0.0
    self.pending: dict | None = None  # a stop of yours, being timed (light or not) until we move off
    self.stopped = False

  def update(self, t: float, v: float, a: float, brake: bool, gas: bool, op_long: bool, lead_close: bool,
             pitch: float, sign_t: float | None, where: dict | None) -> None:
    if self.buf:
      self.odo += max(v, 0.0) * max(0.0, min(t - self.buf[-1].t, 1.0))
    self.buf.append(Sample(t, v, a, brake, gas, op_long, self.odo, pitch))
    while self.buf and t - self.buf[0].t > APPROACH_S + 5.0:
      self.buf.popleft()

    if not self.stopped and v < STOP_V:
      self.stopped = True
      data = None if lead_close else analyze(list(self.buf), len(self.buf) - 1)
      if data is not None:
        data['kind'] = 'sign' if sign_t is not None and t - sign_t <= SIGN_WITHIN_S else None
        data.update(where or {})
        self.pending = {'data': data, 't': t, 'lead': False}
    elif self.stopped and self.pending is not None:
      self.pending['lead'] |= lead_close
      waited = t - self.pending['t']
      if v > MOVE_V or waited >= MAX_WAIT_S:
        self._finish(waited)
    if self.stopped and v > MOVE_V:
      self.stopped = False

  def _finish(self, waited: float) -> None:
    data = self.pending['data']
    data['wait_s'] = round(waited, 1)
    if data['kind'] is None:
      data['kind'] = 'light' if waited >= LIGHT_WAIT_S and not self.pending['lead'] else 'other'
    self.pending = None
    self.record(data)


def append(data: dict, path: Path = HABITS_PATH, max_lines: int = MAX_LINES) -> None:
  path = Path(path)
  path.parent.mkdir(parents=True, exist_ok=True)
  data = {'time': round(time.time()), **data}
  with open(path, 'a') as f:
    f.write(json.dumps(data, separators=(',', ':')) + '\n')
  try:
    lines = path.read_text().splitlines()
    if len(lines) > max_lines:
      tmp = Path(f"{path}.tmp")
      tmp.write_text('\n'.join(lines[-max_lines:]) + '\n')
      tmp.replace(path)
  except OSError:
    pass


def load(path: Path = HABITS_PATH) -> list[dict]:
  out = []
  try:
    for line in Path(path).read_text().splitlines():
      try:
        out.append(json.loads(line))
      except ValueError:
        continue
  except OSError:
    pass
  return out


def _median(xs: list) -> float | None:
  xs = sorted(x for x in xs if x is not None)
  if not xs:
    return None
  n = len(xs)
  return xs[n // 2] if n % 2 else (xs[n // 2 - 1] + xs[n // 2]) / 2


def summary(rows: list[dict]) -> str:
  if not rows:
    return "no stops recorded yet: drive some surface roads with openpilot's gas and brake off"
  out = [f"{len(rows)} of your stops"]
  for kind in ('sign', 'light', 'other'):
    sel = [r for r in rows if r.get('kind') == kind]
    if not sel:
      continue
    def m(key, scale=1.0, fmt='.0f', sel=sel):
      v = _median([None if r.get(key) is None else r[key] * scale for r in sel])
      return '-' if v is None else format(v, fmt)
    where = f"from {m('onset_v', 2.237)} mph, slowing {m('onset_m')} m / {m('onset_s', 1, '.1f')} s out"
    marks = f"gas off {m('gas_off_m')} m, brake {m('brake_m')} m"
    how = f"braking {m('mean_decel', 1, '.2f')} average, {m('peak_decel', 1, '.2f')} firmest, {m('tail_decel', 1, '.2f')} in the last 5 mph"
    out.append(f"  {kind:5s} ({len(sel)}): {where}, {marks}; {how} (medians, m/s2)")
  down = [r for r in rows if r.get('grade_pct', 0) <= -3]
  if down:
    onset, mean = _median([r['onset_m'] for r in down]), _median([r['mean_decel'] for r in down])
    out.append(f"  downhill (3 %+, {len(down)}): slowing {onset:.0f} m out, {mean:.2f} average")
  return '\n'.join(out)


if __name__ == '__main__':
  import argparse
  ap = argparse.ArgumentParser(description="Your recorded braking habits.")
  ap.add_argument('--clear', action='store_true', help="delete everything recorded")
  ap.add_argument('--raw', action='store_true', help="print every stop")
  args = ap.parse_args()
  if args.clear:
    HABITS_PATH.unlink(missing_ok=True)
    print("cleared")
  else:
    rows = load()
    if args.raw:
      for r in rows:
        print(json.dumps(r))
    print(summary(rows))
