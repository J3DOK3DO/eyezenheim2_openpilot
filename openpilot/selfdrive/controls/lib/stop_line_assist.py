"""Stop-line assist: firmer, earlier braking when Experimental Mode stops for a light, stop line or stop sign.

In Experimental Mode the driving model decides where to stop. Drive logs and video showed two problems:
  - red lights: the model's stopping point can be a few metres past the line (stopped on the crosswalk at night)
  - stop signs: the model plans a rolling stop, slowing to ~2 m/s and driving on, never planning zero speed
This aims ~5 m short of the model's stopping point and, at stop signs, turns the rolling stop into a full stop.

Two triggers, both only with no lead car at or before the stop:
  - full stop: the model's planned speed reaches ~0 within its horizon (lights, lines)
  - rolling stop (unless CaliforniaStop is on): the model plans to slow below ROLL_V close ahead while we are at moderate speed,
    AND the car's own Traffic Sign Recognition reported a stop sign within SIGN_MEMORY (fresh messages only).
    Without that confirmation (other cars, decoder not running, stale data) no stop-sign stop happens.
    With MapStopSigns on, a stop sign on our road in OpenStreetMap (map_stopsd) confirms it too, and starts a gentle
    slowdown earlier (see MAP_* below).
    Once committed, the stop point is latched by odometry and held until standstill + HOLD_TIME, because the
    model plans to accelerate through and would otherwise pull the car along. The braking tapers off over the last
    ~7 mph (TAIL_V) so the stop settles gently instead of ending with a dip-and-rebound.
Full stops (lights) use the same tapered profile, aiming STOP_MARGIN short of the model's stop only up to a comfortable
decel (see LIGHT_COMFORT_DECEL) and never letting the car reach the model's own stop point.

Only ever adds braking, never throttle: the output is min(model accel, assist command). The assist command is capped
(speed-dependent, -3.0 m/s2 at speed easing to -1.8 near standstill) and jerk-limited. Gas, a lead appearing before the
stop, leaving Experimental Mode or disengaging cancels it. Any internal error disables it for the drive.
"""
import math
import time

import numpy as np

from openpilot.common.params import Params
from openpilot.common.swaglog import cloudlog
from openpilot.selfdrive.controls.lib.map_stops import read_status as read_map_stop

STOP_V = 0.3  # m/s: model speed treated as a planned full stop
STOP_FRACTION = 0.90  # aim for 90% of the model's stopping distance ...
STOP_MARGIN = 4.5  # ... minus this many metres: converges ~5 m short of the model's stop. Drive video (night, faint
                   # line) showed the model's stop point 3-5 m too far: the car stopped on the crosswalk.
MIN_TARGET_DIST = 0.3  # m
MIN_SPEED = 1.0  # m/s: below this the normal stopping logic finishes a full-stop plan
# Lights seen from far out: the model's 10 s plan ends before the stop (drive log 00000006--1d1e672ad5/5: approaching a
# red at 39 mph the plan ended at 2-4 mph, 80-100 m out, so it never reached STOP_V and the assist never stepped in;
# the model braked late and progressively harder, -0.6 -> -1.2 m/s2, and the driver took over). When the slowest point
# of the plan is its last one, still decelerating and below HORIZON_STOP_V (and well below our speed), the stop is just
# past the horizon: extrapolate it with HORIZON_DECEL_FLOOR, which errs short.
# Coming in fast the plan ends well above walking pace even when it's clearly braking for the light (at 50 mph a plan
# braking 1.2 m/s2 still ends at ~10 m/s), so the end speed is also judged against ours: below HORIZON_STOP_RATIO of
# our speed counts too, if the plan is still braking firmly at its end (HORIZON_MIN_END_DECEL). Extrapolating from a
# higher end speed overshoots the stop (asks for less braking, never more), then converges as we close in.
HORIZON_STOP_V = 4.5  # m/s (~10 mph)
HORIZON_STOP_RATIO = 0.4  # ... and below this fraction of our speed
HORIZON_MIN_END_DECEL = 0.5  # m/s2: a plan ending above HORIZON_STOP_V must still be braking this hard at its end
HORIZON_DECEL_WINDOW = 2.0  # s at the end of the plan to measure its decel over
HORIZON_DECEL_FLOOR = 1.0  # m/s2
ENGAGE_DECEL = -0.6  # m/s2: full-stop trigger only steps in once the required decel is at least this firm
# Wet roads (WetRoads param, set when the wipers come on, cleared on reboot): less grip, so start braking for lights
# earlier and hold a gentler stop rather than needing a firm one late. The firmest braking (A_MIN) is unchanged: if a
# stop does need it, it's still there.
WET_ENGAGE_DECEL = -0.4  # m/s2
WET_LIGHT_COMFORT_DECEL = 1.2  # m/s2
WET_HORIZON_STOP_V = 6.0  # m/s (~13 mph): recognise a stop past the plan's horizon sooner
WET_HORIZON_STOP_RATIO = 0.5
# Lights: the model's stop point often keeps moving ahead as we approach (drive log: still 8 m out at 9 mph, 4 m at
# 7 mph), so aiming a fixed STOP_MARGIN short of it chased a receding target and braked up to -2.2 m/s2 near the line.
# The margin is now only pursued up to LIGHT_COMFORT_DECEL; beyond that we only brake as hard as needed to stop
# LIGHT_HARD_GAP before the model's own stop point (the model would stop there anyway).
LIGHT_COMFORT_DECEL = 1.6  # m/s2
LIGHT_HARD_GAP = 1.0  # m
# A traffic light you've waited at (learned by map_stopsd: where you stood, first in line). When the model stops for a
# light and its stop point is within LEARNED_LIGHT_MATCH of that line, aim for your line instead of ~5 m short of the
# model's point. Still never past the model's own stop point (LIGHT_HARD_GAP): it can only make the stop earlier.
LEARNED_LIGHT_MATCH = 25.0  # m
LEARNED_LIGHT_MARGIN = 0.5  # m short of where you stood
# Curves (CurveSpeedLimit): ease off before a bend so sideways force stays under CURVE_LAT_ACCEL. The bend comes from
# the map's road shape (up to ~300 m ahead, over crests: map_stopsd) or, without tiles, the model's path (~8 s). On a
# test drive up a winding hill the model took a tight bend at 26 mph, 2.0 m/s2 sideways; this keeps it to ~1.5.
CURVE_LAT_ACCEL = 1.5  # m/s2 sideways (relaxed driving is ~1-1.5)
CURVE_ENGAGE = 0.15  # m/s2: start easing off once the bend needs this much slowing ...
CURVE_MAX_DECEL = 1.5  # m/s2 ... at most this (eased in like the map slowdown)
CURVE_MAX_V = 25.0  # m/s (~56 mph): faster than this, leave it alone (freeways)
CURVE_IGNORE_V = 22.0  # m/s: bends that allow faster than this don't matter
CURVE_LOOK_S = 8.0  # s of the model's path to look at
CURVE_MODEL_MAX_DECEL = 1.0  # m/s2: at most this for a bend only the model sees
CURVE_IN_IT_S = 0.5  # s: the model's tightest point closer than this: we're in the bend (or finishing a turn) ...
CURVE_IN_IT_OVER = 1.3  # ... then only slow if sideways force is this x CURVE_LAT_ACCEL ...
CURVE_IN_IT_DECEL = 0.5  # m/s2 ... and gently
HOLD_SLOW_START = 0.3  # m/s2: with a top speed (add-hold --max-mph), start easing down once getting there needs this ...
HOLD_SLOW_MAX = 1.2  # m/s2 ... and at most this (eased in like the map slowdown)
HOLD_OVER_DECEL = 0.5  # m/s2: inside the hold and still over the top speed: ease down
HOLD_CATCH_UP = 0.3  # m/s2: inside a hold with a top speed and below it: speed up to it at most this hard ...
HOLD_NEAR_V = 0.3  # m/s ... until this close to it
HOLD_ACCEL_CAP = 0.0  # m/s2: in a hold-speed spot (map_stops add-hold), never more than this: keep the speed you have
#                        (on a test drive, up a 19 % hill before a left turn, the model asked for +0.4 and 28 mph)
GREEN_LOOK_S, GREEN_SPEEDUP = 2.0, 0.5  # s, m/s: the model planning this much faster this soon means green
LEARNED_LIGHT_LATCH = 35.0  # m: from this close, hold the stop at your line (the model would creep on to its own point
#                             at walking pace); let go as soon as the model stops planning to stop (it turned green)

# rolling stops (stop signs): the model slows below ROLL_V close ahead and drives on
ROLL_V = 2.6  # m/s: planned minimum speed that counts as a rolling stop
ROLL_MAX_DIST = 35.0  # m: only when the slow point is this close (red lights commit to a full stop before this)
ROLL_MIN_DIST = 2.0  # m
ROLL_SPEED = (3.0, 12.0)  # m/s: our speed range for the rolling-stop trigger
HOLD_TIME = 1.0  # s at standstill before handing back to the model
COOLDOWN_DIST = 15.0  # m to travel after a stop-sign stop before another can trigger
STANDSTILL_V = 0.15  # m/s
HOLD_ACCEL = -1.0  # m/s2 while holding at the stop
OVERSHOOT_RELEASE = 3.0  # m: if we are this far past the latched stop and still moving, let go (don't stop mid-intersection)
LATCH_TIMEOUT = 10.0  # s: a latched stop-sign stop never lasts longer than this, or than a steady stop from the speed
#                       and distance it latched at would take (2 d / v) plus LATCH_SPARE: a gentle downhill stop
#                       locked on ~27 m out at 8 mph takes ~12 s and was let go 4 m short of the mark
LATCH_SPARE = 5.0  # s

A_MIN = -3.0  # m/s2: firmest the assist will ask for (car limit is -3.5)
# ...and less near the end of the stop, so the extra braking happens early rather than as a jab at walking pace
A_MIN_BP_V = [2.0, 4.0, 8.0]  # m/s
A_MIN_V = [-1.8, -2.2, A_MIN]  # m/s2
JERK = 2.5  # m/s3: how fast the assist command may firm up
RELEASE_JERK = 4.0  # m/s3: how fast it may let go
LEAD_CLEARANCE = 5.0  # m: a lead within stop point + this means the stop is for the lead, not a line
TSR_SERVICE = 'customReservedRawData1'  # honda_objectd: header (version=2, tsr_code) + tracked objects
TSR_VERSION, TSR_STOP = 2, 121  # car's Traffic Sign Recognition code for a stop sign
SIGN_MEMORY = 3.0  # s: a stop sign recognised this recently confirms a rolling stop as a stop sign
# Map stop signs (MapStopSigns, map_stopsd): a stop sign on our road ahead in OpenStreetMap. Drive 0000002d (11:31-11:33):
# the car's TSR never reported the two stop signs, the model planned rolling stops, and the driver braked at -4.1 m/s2.
# - it confirms the model's rolling stop like a TSR stop sign does, when it's within the rolling-stop range (+ slack)
# - and, coming in faster, it starts a gentle slowdown early, down to MAP_TARGET_V by MAP_MARGIN before the mapped
#   stop. The full stop itself is still only made where the model plans its rolling stop (map positions are only as
#   good as GPS, a few metres), so a stale map at worst slows us to ~7 mph; gas cancels.
MAP_CONFIRM_SLACK = 40.0  # m beyond ROLL_MAX_DIST
MAP_TARGET_V = 3.0  # m/s (~7 mph): where the early slowdown hands over to the model's stop
MAP_MARGIN = 12.0  # m before the mapped stop to be down to MAP_TARGET_V
MAP_MAX_DIST = 250.0  # m
MAP_READ_EVERY = 0.25  # s
# Like a driver who sees the sign from afar: lift off and coast first, then one steady, gentle brake, eased in and out.
MAP_COAST_TIME = 8.0  # s: within this much driving time of the slow point, lift off ...
MAP_COAST_A = -0.35  # m/s2 ... to about what letting go of the pedal gives
SIGN_NEED_FACTOR = 1.6  # the slowdown never brakes more than this x a steady stop at the sign itself (or MAP_BRAKE_A)
COAST_FILL = 0.85  # ... and only once lifting off takes about all the room left (not done long before the sign)
MAP_BRAKE_A = 1.0  # m/s2: once a steady stop needs this much, brake that steadily (a relaxed stop)
MAP_MAX_DECEL = 1.8  # m/s2: only if the stop turns up late (e.g. the tile arrived late)
MAP_JERK = 0.8  # m/s3: how fast the map slowdown may firm up (the assist's own JERK is 2.5)
# Downhill (pitch from the comma's gyro and accelerometer, carControl.orientationNED; positive is uphill, checked against
# GPS altitude on drives 2d/2e/30): gravity pushes the car on, g x sin(slope), 0.9 m/s2 on a 9 % grade, more than the
# lift-off coast slows it. Like a driver does there: start sooner, brake steadily sooner (so gentler), done a bit earlier.
G = 9.81
PITCH_TAU = 1.0  # s: smoothing (bumps and braking dive aren't the slope)
DOWNHILL_MAX = 2.0  # m/s2 counted at most (~20 %)
DOWNHILL_COAST_TIME = 4.0  # s more coasting time per m/s2 downhill
DOWNHILL_BRAKE = 0.6  # MAP_BRAKE_A lowered this much per m/s2 downhill ...
DOWNHILL_BRAKE_MIN = 0.45  # ... to at least this
DOWNHILL_MARGIN = 15.0  # m earlier per m/s2 downhill, at most 15 m; your own stop's lock moves out with it ...
DOWNHILL_TARGET_V = -1.0  # m/s per m/s2 downhill: ... and the hand-over is FASTER (about 9 mph at 27 m on a 10 % hill),
DOWNHILL_TARGET_MIN, DOWNHILL_TARGET_MAX = 3.0, 4.2  # m/s: then one long gentle brake (~0.3 m/s2) to the mark.
# Two test drives pulled opposite ways: arriving at 12 mph 35 m out on a 15 % hill felt too fast, while slowing to 6 mph
# 29 m out on a 10 % hill (hand-over at 4.5 mph) felt like crawling: the driver gassed it, then braked hard. A driver
# downhill starts the final stop earlier rather than slowing early and creeping: ~11.6 and ~8.8 mph there now.
# Your own stops (map_stops "mine:"): you marked them where the car should stop and GPS is good to ~1 m, so the final
# stop goes to the mark instead of the model's slow point. On a test drive the map slowdown had us at ~7 mph,
# just under ROLL_SPEED, the rolling-stop trigger never latched, and a
# -1.7 m/s2 jab came ~13 m short of the sign; the driver pressed the gas.
MY_LATCH_DIST = MAP_MARGIN + 6.0  # m: within this of your own stop (as the map slowdown ends), lock the stop onto it
MY_STOP_MARGIN = 1.5  # m short of your mark
MINE_LATCH_NEED = 0.85  # m/s2: your own stop also locks on once a steady stop to the mark needs this (like a driver
#                         picking their moment: ~1.0 m/s2 from ~22 m at 18 mph in the braking recorder) ...
MINE_SLOWDOWN_EXCESS = 4.5  # m/s ... and coming in less than this above the hand-over speed, there's no early
#                             slowdown: on a test drive 15 mph from 70 m out took 20 s at 0.35 m/s2 (cars behind)
MY_SLOWING_RATIO = 0.7  # the model must still plan to slow (to below ROLL_V or this part of our speed) ahead
MY_DECEL = (0.3, 2.0)  # m/s2: the steady stop to your mark, at least / at most
MY_FLOOR_NEAR = 6.0  # m: the "at least" applies from here in
SIGN_COMFORT_DECEL = 2.2  # m/s2: if the sign is confirmed late, stop a little closer (never past the slow point) rather than brake harder
SIGN_SLOW_POINT_GAP = 1.0  # m: the stop is always at least this far before the model's slow point
# stop signs aim half as far short of the model's slow point as lights do (lights: 90% - 4.5 m, ~8 m short at 35 m).
# Driver feedback: stops ended too far back from the sign; this halves that gap to ~4 m.
SIGN_STOP_FRACTION = 0.95
SIGN_STOP_MARGIN = 2.25  # m
# stop-sign stops ease off at the end, like a driver feathering the brake, instead of holding ~2 m/s2 down to walking
# pace and letting go all at once (drive logs: -1.8..-2.3 m/s2 held to ~1 m/s, then a dip-and-rebound at the stop).
# Below TAIL_V the decel tapers linearly from TAIL_A[1] to TAIL_A[0] at standstill; the approach above TAIL_V
# brakes slightly earlier to leave room for that tail, so the car still stops at the same point.
TAIL_V = 3.0  # m/s (~7 mph)
TAIL_A = (0.7, 1.6)  # m/s2 of braking at standstill, at TAIL_V (enough at the end to settle, not creep)
_TAIL_K = (TAIL_A[1] - TAIL_A[0]) / TAIL_V


def _mine_decel(v_ego: float, remaining: float) -> float:
  """Your own stop: one steady, light brake to the mark (v^2 / 2d, recomputed each step so it converges on the mark),
  instead of the stop-sign tail, which brakes ~1.6 m/s2 in the last 7 mph for stops confirmed late. The 0.3 m/s2
  floor only in the last MY_FLOOR_NEAR m: further out (a downhill lock-on at ~29 m, arriving slow) it made the car
  crawl to a halt well short of the mark."""
  need = v_ego * v_ego / (2.0 * max(remaining, MIN_TARGET_DIST))
  lo = MY_DECEL[0] if remaining <= MY_FLOOR_NEAR else 0.05
  return -float(np.clip(need, lo, MY_DECEL[1]))


def _floor(v_ego: float) -> float:
  return float(np.interp(v_ego, A_MIN_BP_V, A_MIN_V))


def _tail_a(v: float) -> float:
  """Braking (positive) on the tapered tail at speed v."""
  return TAIL_A[0] + _TAIL_K * v


def _tail_dist(v: float) -> float:
  """Distance to standstill from speed v (<= TAIL_V) following the tapered tail: integral of u / a(u) du."""
  v = min(max(v, 0.0), TAIL_V)
  return v / _TAIL_K - TAIL_A[0] / _TAIL_K ** 2 * float(np.log1p(_TAIL_K * v / TAIL_A[0]))


def _sign_decel(v_ego: float, remaining: float) -> float:
  """Acceleration to stop at `remaining` metres: steady braking down to TAIL_V, then the tapered tail.
  Closed loop on position: above TAIL_V it adjusts either way; on the tail it only ever firms up if short of room
  (with spare room it keeps the tail and stops a few tens of cm early rather than creeping in)."""
  remaining = max(remaining, MIN_TARGET_DIST)
  if v_ego > TAIL_V:
    room = remaining - _tail_dist(TAIL_V)
    if room > 0.5:
      a = -(v_ego * v_ego - TAIL_V * TAIL_V) / (2.0 * room)
    else:  # no room left for a tail: plain constant-decel stop
      a = -v_ego * v_ego / (2.0 * remaining)
  else:
    a = -_tail_a(v_ego) * max(1.0, _tail_dist(v_ego) / remaining)  # firmer only if short of room, never softer
  return max(min(a, 0.0), _floor(v_ego))


class StopLineAssist:
  def __init__(self, dt: float):
    self.dt = dt
    self.pitch = 0.0  # rad, smoothed; positive uphill
    self.downhill = 0.0  # m/s2 gravity pushes us on
    self.params = Params()
    self.enabled = self.params.get_bool("StopLineAssist")
    self.sign_enabled = not self.params.get_bool("CaliforniaStop")
    self.wet = self.params.get_bool("WetRoads") and self.params.get_bool("WetRoadsAuto")
    self.counter = 0
    self.failed = False  # any unexpected error switches the assist off for the drive; planning continues untouched

    self.odo = 0.0
    self.cmd = 0.0  # assist's own acceleration command while active
    self.active = False
    self.sign_stop_at: float | None = None  # odometer position of a latched stop-sign stop
    self.hold_t = 0.0
    self.latch_t = 0.0
    self.cooldown_until = -1.0
    self.t = 0.0
    self.sign_seen_t = -1e9
    self.tsr_mono = 0
    self.map_enabled = self.params.get_bool("MapStopSigns")
    self.map_stop_at: float | None = None  # odometer position of the mapped stop sign ahead
    self.map_light_at: float | None = None  # odometer position of the line at a learned traffic light ahead
    self.hold_at: float | None = None  # odometer position of a hold-speed spot ahead ...
    self.hold_logged = False
    self.hold_before = 0.0  # ... held from this far before it ...
    self.hold_max_v: float | None = None  # ... at most this fast (m/s), or the speed we arrive with
    self.hold_zone = False  # in a hold with a start point: held until map_stopsd says it's over
    self.curve_at: float | None = None  # odometer position of the bend ahead on the map's road ...
    self.curve_radius = 0.0  # ... and its radius (m)
    self.curve_enabled = True
    self.curve_logged = False
    self.map_time = 0.0
    self.map_next_read = 0.0
    self.map_driving = False  # the current command is the map slowdown: firm up gently
    self.map_releasing = False  # the map slowdown ended: let go as gently as it came on
    self.map_braking = False
    self.map_coasting = False  # past the coasting stage for this stop: keep braking steadily to the hand-off
    self.map_mine = False  # the map stop ahead is one of your own (precise)
    self.map_logged = False  # the map slowdown's start has been logged
    self.sign_mine = False  # the latched stop is at your own mark: steady light braking, not the tail
    self.sign_light = False  # the latched stop is your line at a traffic light: let go if the model drives on (green)
    self.latch_limit = LATCH_TIMEOUT  # s this latched stop may last
    self.map_node = ''

  # ------------------------------------------------------------ triggers
  @staticmethod
  def _plan(sm):
    model = sm['modelV2']
    v = np.asarray(model.velocity.x, dtype=np.float64)
    x = np.asarray(model.position.x, dtype=np.float64)
    if v.size == 0 or x.size != v.size:
      return None, None, None
    t = np.asarray(model.velocity.t, dtype=np.float64)
    return v, x, (t if t.size == v.size else None)

  @staticmethod
  def _lead_before(sm, dist: float) -> bool:
    lead = sm['radarState'].leadOne
    return bool(lead.present and lead.dRel < dist + LEAD_CLEARANCE)

  @staticmethod
  def _horizon_stop_x(v_ego: float, v, x, t, horizon_v: float = HORIZON_STOP_V,
                      ratio: float = HORIZON_STOP_RATIO) -> float | None:
    """Stop point just past the end of the model's plan, if the plan is braking toward a stop it doesn't reach in time."""
    if t is None or t.size != v.size or v.size < 3:
      return None
    if int(np.argmin(v)) < v.size - 2:  # slows then speeds up again: a rolling stop or a slowdown, not a stop
      return None
    v_end = float(v[-1])
    if not (STOP_V <= v_end < ratio * v_ego):
      return None
    k = int(np.searchsorted(t, t[-1] - HORIZON_DECEL_WINDOW))
    if k >= v.size - 1 or v[k] <= v_end:  # not decelerating at the end
      return None
    end_decel = (float(v[k]) - v_end) / float(t[-1] - t[k])
    if v_end >= horizon_v and end_decel < HORIZON_MIN_END_DECEL:  # fast end of plan: only if still braking firmly
      return None
    decel = max(end_decel, HORIZON_DECEL_FLOOR)
    return float(x[-1]) + v_end * v_end / (2.0 * decel)

  def _model_stop_x(self, v_ego: float, v, x, t=None) -> float | None:
    """Where the model plans to come to a full stop (a light or a line), or None."""
    stopped = np.nonzero(v < STOP_V)[0]
    if stopped.size:
      return float(x[stopped[0]])
    return (self._horizon_stop_x(v_ego, v, x, t, WET_HORIZON_STOP_V, WET_HORIZON_STOP_RATIO) if self.wet else
            self._horizon_stop_x(v_ego, v, x, t))

  def _full_stop_target(self, sm, v_ego: float, v, x, t=None) -> float | None:
    """Decel to stop before a light/line the model already plans to stop at."""
    if v_ego < MIN_SPEED:
      return None
    stop_x = self._model_stop_x(v_ego, v, x, t)
    if stop_x is None:
      return None
    if self._lead_before(sm, stop_x):
      return None
    target = max(MIN_TARGET_DIST, STOP_FRACTION * stop_x - STOP_MARGIN)
    line = None if self.map_light_at is None else self.map_light_at - self.odo
    if line is not None and line > 0.0 and abs(line - stop_x) <= LEARNED_LIGHT_MATCH:
      target = max(MIN_TARGET_DIST, line - LEARNED_LIGHT_MARGIN)  # your line at this light
    if -v_ego * v_ego / (2.0 * target) > (WET_ENGAGE_DECEL if self.wet else ENGAGE_DECEL):
      return None
    comfort = min(WET_LIGHT_COMFORT_DECEL if self.wet else LIGHT_COMFORT_DECEL, _tail_a(v_ego))  # eases off in the last ~7 mph like the stop-sign tail
    a_margin = max(_sign_decel(v_ego, target), -comfort)  # aim short of the model, comfortably
    a_bound = _sign_decel(v_ego, stop_x - LIGHT_HARD_GAP)  # but always stop before the model's own stop point
    a = min(a_margin, a_bound)
    if v_ego <= TAIL_V:
      # last ~7 mph: the model's stop point jumps around at walking pace (log 0000021b/6: "1.5 m ahead" at 3 mph while
      # the model itself braked 0.9 m/s2 and stopped fine), so chasing it gave a 1.8 m/s2 jab at the end. Cap at the
      # gentle tail; the output is still min(model, assist), so we never stop later than the model would.
      a = max(a, -_tail_a(v_ego))
    return a

  def _rolling_stop_dist(self, sm, v_ego: float, v, x) -> float | None:
    """Distance to stop at if the model is planning a rolling stop (stop sign), else None."""
    if not (ROLL_SPEED[0] < v_ego < ROLL_SPEED[1]) or self.odo < self.cooldown_until:
      return None
    i = int(np.argmin(v))
    if v[i] >= ROLL_V or v[i] < STOP_V:  # a planned full stop is handled by the full-stop trigger
      return None
    slow_x = float(x[i])
    if not (ROLL_MIN_DIST < slow_x < ROLL_MAX_DIST) or self._lead_before(sm, slow_x):
      return None
    dist = max(MIN_TARGET_DIST, SIGN_STOP_FRACTION * slow_x - SIGN_STOP_MARGIN)
    # confirmed late (close to the sign): ease the stop point toward the slow point instead of braking harder
    comfortable = max(v_ego * v_ego - TAIL_V * TAIL_V, 0.0) / (2.0 * SIGN_COMFORT_DECEL) + _tail_dist(min(v_ego, TAIL_V))
    return max(dist, min(comfortable, slow_x - SIGN_SLOW_POINT_GAP))

  def _update_sign(self, sm):
    """Remember when a *fresh* message last reported a stop sign; stale data can't confirm anything."""
    mono = sm.logMonoTime[TSR_SERVICE] if hasattr(sm, 'logMonoTime') else 0
    if mono == 0 or mono == self.tsr_mono:
      return
    self.tsr_mono = mono
    raw = bytes(sm[TSR_SERVICE])
    if len(raw) >= 2 and raw[0] == TSR_VERSION and raw[1] == TSR_STOP:
      self.sign_seen_t = self.t

  def _sign_confirmed(self) -> bool:
    return self.t - self.sign_seen_t < SIGN_MEMORY or self._map_confirms()

  # ------------------------------------------------------------ map stop signs
  def _update_map(self, v_ego: float, now: float | None = None) -> None:
    """Take the latest map stop as an odometer position, so it moves smoothly between the once-a-second updates."""
    if not self.map_enabled:
      self.map_stop_at = self.map_light_at = self.hold_at = None
      return
    now = time.monotonic() if now is None else now
    if now < self.map_next_read:
      return
    self.map_next_read = now + MAP_READ_EVERY
    d = read_map_stop(now)
    if d is None:
      self.map_stop_at = self.map_light_at = self.hold_at = self.curve_at = None
      return
    if d['time'] == self.map_time:
      return
    self.map_time = d['time']
    late = max(v_ego, 0.0) * max(now - float(d['time']), 0.0)
    self.map_light_at = None if d.get('light_dist') is None else self.odo + float(d['light_dist']) - late
    self.hold_at = None if d.get('hold_dist') is None else self.odo + float(d['hold_dist']) - late
    self.hold_before = float(d.get('hold_before') or 0.0)
    self.hold_max_v = None if d.get('hold_max_mph') is None else float(d['hold_max_mph']) / 2.237
    self.hold_zone = bool(d.get('hold_zone'))
    self.curve_at = None if d.get('curve_dist') is None else self.odo + float(d['curve_dist']) - late
    self.curve_radius = float(d.get('curve_radius') or 0.0)
    if d.get('stop_dist') is not None and d.get('stop_sure'):
      self.map_stop_at = self.odo + float(d['stop_dist']) - max(v_ego, 0.0) * max(now - float(d['time']), 0.0)
      self.map_node = str(d.get('node') or '')
      self.map_mine = self.map_node.startswith('mine:')
    else:
      self.map_stop_at, self.map_mine, self.map_node = None, False, ''

  def _map_remaining(self) -> float | None:
    return None if self.map_stop_at is None else self.map_stop_at - self.odo

  def _map_confirms(self) -> bool:
    rem = self._map_remaining()
    return rem is not None and 0.0 < rem < ROLL_MAX_DIST + MAP_CONFIRM_SLACK

  def _map_slowdown(self, sm, v_ego: float) -> float | None:
    """Early slowdown toward a mapped stop sign on our road, the way a driver does it from afar: coast, then brake
    steadily and gently down to MAP_TARGET_V by MAP_MARGIN before the sign, where the stop-sign stop takes over."""
    rem = self._map_remaining()
    down = self.downhill
    margin = MAP_MARGIN + self._downhill_extra()
    target_v = self._handover_v()
    if rem is None or not (margin < rem < MAP_MAX_DIST) or v_ego <= target_v or not self.sign_enabled:
      self.map_braking = self.map_coasting = False
      return None
    if self.map_mine and v_ego - target_v < MINE_SLOWDOWN_EXCESS and not (self.map_braking or self.map_coasting):
      # your own stop, coming in slowly: no early slowdown, it's one steady stop when the time comes (the lock-on).
      # If it's time and the model doesn't see the stop yet (so no lock-on), lift off: the map slows us, never stops us.
      if MINE_LATCH_NEED is not None and v_ego * v_ego / (2.0 * max(rem - MY_STOP_MARGIN, 0.5)) >= MINE_LATCH_NEED:
        return MAP_COAST_A
      return None
    if self._lead_before(sm, rem):
      self.map_braking = self.map_coasting = False
      return None
    room = max(rem - margin, 1.0)
    need = (v_ego * v_ego - target_v * target_v) / (2.0 * room)  # steady braking that just makes it ...
    to_sign = v_ego * v_ego / (2.0 * max(rem - MY_STOP_MARGIN, 1.0))  # stopping right at the sign
    need = min(need, max(SIGN_NEED_FACTOR * to_sign, MAP_BRAKE_A))  # ... never far more than that
    # (the downhill margin grows with the slope: entering a hill close to the sign, room collapsed to 1 m: "9 m/s2")
    brake_at = max(MAP_BRAKE_A - DOWNHILL_BRAKE * down, DOWNHILL_BRAKE_MIN)
    if need >= brake_at or self.map_braking:  # once braking, stay on it (no flicking back to coasting)
      if not self.map_braking and down > 0.1:
        msg = f"map stop {rem:.0f} m, downhill {down:.2f} m/s2: braking steadily at {need:.2f} m/s2 from {v_ego:.1f} m/s"
        cloudlog.info(f"stop_line_assist: {msg}")
      self.map_braking = True
      return -min(need, MAP_MAX_DECEL)
    coast_dist = (v_ego * v_ego - target_v * target_v) / (2.0 * -MAP_COAST_A)  # how far lifting off takes to get there
    if self.map_coasting or (room / v_ego <= MAP_COAST_TIME + DOWNHILL_COAST_TIME * down and coast_dist >= COAST_FILL * room):
      self.map_coasting = True  # once lifted off, stay off (until braking takes over or we're slow enough)
      return MAP_COAST_A  # lift off only when it just about gets us there: never slows to a crawl early
    return None

  def _curve_target(self, sm, v_ego: float) -> float | None:
    """Ease off before a bend so sideways force stays under CURVE_LAT_ACCEL; never speed up into it. None: no bend that
    matters (or the setting is off, or we're going freeway speeds)."""
    if not self.curve_enabled or v_ego > CURVE_MAX_V or v_ego < 3.0:
      self.curve_logged = False
      return None
    bends = []  # (metres ahead, speed that's fine there, from)
    in_it, over = False, False
    if self.curve_at is not None and self.map_enabled and self.curve_radius > 0.0:
      bends.append((self.curve_at - self.odo, math.sqrt(CURVE_LAT_ACCEL * self.curve_radius), 'map'))
    try:
      mv = sm['modelV2']
      t, vp, xp, yr = (np.asarray(mv.velocity.t), np.asarray(mv.velocity.x), np.asarray(mv.position.x),
                       np.asarray(mv.orientationRate.z))
      if len(yr) == len(vp) == len(xp) == len(t) and len(t) > 3:
        k = np.abs(yr) / np.maximum(vp, 1.0)
        k = np.array([np.median(k[max(0, i - 1):i + 2]) for i in range(len(k))])  # one odd point isn't a bend
        i = int(np.argmax(np.where(t <= CURVE_LOOK_S, k, 0.0)))
        if k[i] > 1e-4:
          if t[i] < CURVE_IN_IT_S:  # tightest right where we are: in the bend or leaving it (a turn we're finishing)
            in_it = True
            over = v_ego * v_ego * float(k[i]) > CURVE_IN_IT_OVER * CURVE_LAT_ACCEL
          bends.append((float(xp[i]), math.sqrt(CURVE_LAT_ACCEL / float(k[i])), 'model'))
    except (KeyError, AttributeError, TypeError, ValueError):
      pass
    need, close_ok, src = 0.0, None, ''
    for dist, v_ok, where in bends:
      if v_ok > CURVE_IGNORE_V or dist < -10.0:
        continue
      if where == 'model' and in_it:
        n = CURVE_IN_IT_DECEL if over else 0.0  # don't brake through a bend we're in: just don't speed up
      else:
        n = (v_ego - v_ok) / 1.0 if dist <= 3.0 else (v_ego * v_ego - v_ok * v_ok) / (2.0 * max(dist - 0.5 * v_ego, 3.0))
      if where == 'model':
        n = min(n, CURVE_MODEL_MAX_DECEL)  # the model sees bends late (~30 m): never brake hard on its word
      if n > need:
        need, src = n, where
      if dist < 120.0:
        close_ok = v_ok if close_ok is None else min(close_ok, v_ok)
    if need >= CURVE_ENGAGE:
      if not self.curve_logged:
        cloudlog.info(f"stop_line_assist: easing off for a bend ({src}) at {v_ego * 2.237:.0f} mph, {need:.2f} m/s2")
        self.curve_logged = True
      return -min(need, CURVE_MAX_DECEL)
    self.curve_logged = False
    if close_ok is not None and v_ego >= close_ok - 0.3:
      return 0.0  # at the speed the bend allows: don't speed up into it
    return None

  def _hold_target(self, v_ego: float) -> float | None:
    """A hold-speed spot ahead: inside its zone (hold_before m up to the point), no speeding up, and with a top speed,
    ease down to it, starting before the zone so we're at it on entering. None: nothing to do."""
    if self.hold_at is None or not self.map_enabled:
      self.hold_logged = False
      return None
    rem = self.hold_at - self.odo
    if rem <= 0.0 and not self.hold_zone:
      self.hold_logged = False
      return None
    to_zone = -1.0 if self.hold_zone else rem - self.hold_before  # a start-point hold: we're in it
    over = self.hold_max_v is not None and v_ego > self.hold_max_v + 0.2
    if to_zone > 0.0:  # not in the zone yet: only slowing for a top speed
      if not over:
        return None
      need = (v_ego * v_ego - self.hold_max_v * self.hold_max_v) / (2.0 * max(to_zone, 5.0))
      if need < HOLD_SLOW_START:
        return None
      a = -min(need, HOLD_SLOW_MAX)
    elif over:
      a = -HOLD_OVER_DECEL
    elif self.hold_max_v is not None and v_ego < self.hold_max_v - HOLD_NEAR_V:
      a = HOLD_CATCH_UP  # under the top speed: may speed up to it, gently
    else:
      a = HOLD_ACCEL_CAP
    if not self.hold_logged:
      cap = '' if self.hold_max_v is None else f", top speed {self.hold_max_v * 2.237:.0f} mph"
      cloudlog.info(f"stop_line_assist: holding speed, hold spot {rem:.0f} m ahead at {v_ego * 2.237:.0f} mph{cap}")
      self.hold_logged = True
    return a

  def _handover_v(self) -> float:
    """Speed the map slowdown brings us down to before the stop itself (faster downhill: then one long gentle brake)."""
    if self.downhill <= 0.0:
      return MAP_TARGET_V
    return float(np.clip(MAP_TARGET_V - DOWNHILL_TARGET_V * self.downhill, DOWNHILL_TARGET_MIN, DOWNHILL_TARGET_MAX))

  def _downhill_extra(self) -> float:
    """Metres earlier the slowdown ends (and your own stop locks on) going downhill."""
    return min(DOWNHILL_MARGIN * self.downhill, DOWNHILL_MARGIN)

  def _update_pitch(self, sm) -> None:
    """Smoothed downhill push (m/s2, 0 on the flat or uphill) from the comma's pitch."""
    try:
      ned = sm['carControl'].orientationNED
      pitch = float(ned[1]) if len(ned) == 3 else None
    except (KeyError, AttributeError, TypeError, IndexError):
      pitch = None
    if pitch is None or not math.isfinite(pitch):
      return
    a = min(1.0, self.dt / PITCH_TAU)
    self.pitch += a * (pitch - self.pitch)
    self.downhill = min(max(-G * math.sin(self.pitch), 0.0), DOWNHILL_MAX)

  # ------------------------------------------------------------ update
  def _target(self, sm, v_ego: float) -> float | None:
    ss = sm['selfdriveState']
    if not ss.experimentalMode or not ss.enabled or sm['carState'].gasPressed:
      self.sign_stop_at = None
      return None
    v, x, t = self._plan(sm)
    if v is None:
      return None

    # latched stop-sign stop: brake to the latched point, hold briefly, then hand back to the model
    if self.sign_stop_at is not None:
      remaining = self.sign_stop_at - self.odo
      self.latch_t += self.dt
      overshot = remaining < -OVERSHOOT_RELEASE and v_ego > STANDSTILL_V
      if self.sign_light and self._model_speeding_up(v, t, v_ego):
        self.sign_stop_at = None  # the light turned green: the model no longer stops, neither do we
        cloudlog.info("stop_line_assist: light stop let go, the model drives on (green)")
        return None
      if self._lead_before(sm, max(remaining, 0.0)) or overshot or self.latch_t > self.latch_limit:
        self.sign_stop_at = None
        self.cooldown_until = self.odo + COOLDOWN_DIST
        return None
      if v_ego < STANDSTILL_V:
        self.hold_t += self.dt
        if self.hold_t >= HOLD_TIME:
          self.sign_stop_at = None
          self.cooldown_until = self.odo + COOLDOWN_DIST
          return None
        return HOLD_ACCEL
      self.hold_t = 0.0
      return _mine_decel(v_ego, remaining) if self.sign_mine else _sign_decel(v_ego, remaining)

    line = None if self.map_light_at is None else self.map_light_at - self.odo
    if line is not None and MIN_TARGET_DIST < line <= LEARNED_LIGHT_LATCH and v_ego > MIN_SPEED:
      stop_x = self._model_stop_x(v_ego, v, x, t)
      if stop_x is not None and abs(line - stop_x) <= LEARNED_LIGHT_MATCH and not self._lead_before(sm, line):
        dist = max(line - LEARNED_LIGHT_MARGIN, MIN_TARGET_DIST)
        self._latch(dist, f"your line at this light (model's stop {stop_x:.0f} m)", v_ego)
        self.sign_mine = self.sign_light = True
        return _mine_decel(v_ego, dist)

    full = self._full_stop_target(sm, v_ego, v, x, t)
    if full is not None:
      return full

    if self.sign_enabled and self.map_mine:
      rem = self._map_remaining()
      need = v_ego * v_ego / (2.0 * max((rem or 0.0) - MY_STOP_MARGIN, 0.5))  # a steady stop to the mark from here
      handed = v_ego <= self._handover_v() + 0.5  # the downhill slowdown brought us down: lock on where it ended
      by_dist = rem is not None and rem <= MY_LATCH_DIST + (self._downhill_extra() if handed else 0.0) and \
        self._model_slowing(v, v_ego)
      by_need = rem is not None and rem < MAP_MAX_DIST and MINE_LATCH_NEED is not None and need >= MINE_LATCH_NEED and \
        self._model_slowing(v, v_ego)  # the map alone slows us, never stops us: the model has to see something too
      if rem is not None and MIN_TARGET_DIST < rem and v_ego > MIN_SPEED and (by_dist or by_need) and \
         not self._lead_before(sm, rem):
        dist = max(rem - MY_STOP_MARGIN, MIN_TARGET_DIST)
        self._latch(dist, f"your own stop ({self.map_node[5:]})", v_ego)
        self.sign_mine = True
        return _mine_decel(v_ego, dist)

    mine_ahead = self.map_mine and self._map_confirms()  # your mark decides where to stop, not the model's slow point
    if self.sign_enabled and self._sign_confirmed() and not mine_ahead:
      dist = self._rolling_stop_dist(sm, v_ego, v, x)
      if dist is not None:
        self._latch(dist, 'map' if self._map_confirms() else 'car sign recognition', v_ego)
        return _sign_decel(v_ego, dist)
    a = self._map_slowdown(sm, v_ego)
    if a is not None and not self.map_logged:
      cloudlog.info(f"stop_line_assist: map slowdown for {self.map_node} {self._map_remaining():.0f} m ahead "
                    f"at {v_ego * 2.237:.0f} mph ({'braking' if a < MAP_COAST_A else 'coasting'})")
    self.map_driving = self.map_logged = a is not None
    return a

  def _latch(self, dist: float, source: str, v_ego: float) -> None:
    self.sign_stop_at = self.odo + dist
    self.latch_limit = max(LATCH_TIMEOUT, 2.0 * dist / max(v_ego, MIN_SPEED) + LATCH_SPARE)
    self.sign_mine = self.sign_light = False
    self.hold_t = self.latch_t = 0.0
    cloudlog.info(f"stop_line_assist: stop-sign stop {dist:.1f} m ahead at {v_ego * 2.237:.0f} mph, from {source}")

  @staticmethod
  def _model_speeding_up(v, t, v_ego: float) -> bool:
    """The model plans to go faster in the next 2 s: at a light, it turned green. (Creeping on toward its own stop
    point at walking pace is not speeding up, so that doesn't let go of your line.)"""
    if v.size == 0:
      return False
    ahead = float(np.interp(GREEN_LOOK_S, t, v)) if t is not None and len(t) == len(v) else float(v[-1])
    return ahead > v_ego + GREEN_SPEEDUP

  @staticmethod
  def _model_slowing(v, v_ego: float) -> bool:
    """The model still plans to slow down ahead (it sees something), whatever the speed."""
    if v.size == 0:
      return False
    slowest = float(np.min(v))
    return slowest < STOP_V or slowest < MY_SLOWING_RATIO * v_ego  # relative: at walking pace any plan looks "slow"

  def update(self, sm, v_ego: float, a_e2e: float) -> float:
    """Returns the e2e acceleration with the assist applied (never higher than a_e2e)."""
    if self.counter % 50 == 0:
      self.enabled = self.params.get_bool("StopLineAssist")
      self.sign_enabled = not self.params.get_bool("CaliforniaStop")
      self.wet = self.params.get_bool("WetRoads") and self.params.get_bool("WetRoadsAuto")
      self.map_enabled = self.params.get_bool("MapStopSigns")
      self.curve_enabled = self.params.get_bool("CurveSpeedLimit")
    self.counter += 1
    self.t += self.dt
    self.odo += max(v_ego, 0.0) * self.dt
    self._update_pitch(sm)

    target = None
    self.map_driving = False
    if self.enabled and not self.failed:
      try:
        self._update_sign(sm)
        self._update_map(v_ego)
        target = self._target(sm, v_ego)
        for extra in (self._hold_target(v_ego), self._curve_target(sm, v_ego)):
          if extra is not None:
            if target is None:
              self.map_driving = True  # gentle, like the map slowdown
            target = extra if target is None else min(target, extra)
      except Exception:
        cloudlog.exception("stop_line_assist: disabled after an error")
        self.failed = True
        self.sign_stop_at = None

    if target is not None:
      if not self.active:
        self.active, self.cmd = True, a_e2e  # start from where the model is, then firm up smoothly
      jerk, release = (MAP_JERK, MAP_JERK) if self.map_driving else (JERK, RELEASE_JERK)
      self.cmd = float(np.clip(target, self.cmd - jerk * self.dt, self.cmd + release * self.dt))
      self.map_releasing = self.map_driving
    elif self.active:
      self.cmd += (MAP_JERK if self.map_releasing else RELEASE_JERK) * self.dt  # let go smoothly
      if self.cmd >= a_e2e:
        self.active = self.map_releasing = False

    if not self.active:
      return a_e2e
    self.cmd = max(self.cmd, A_MIN)
    return min(a_e2e, self.cmd)  # never less braking than the model asked for
