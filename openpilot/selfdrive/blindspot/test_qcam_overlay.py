import types
from fractions import Fraction

import numpy as np

from openpilot.selfdrive.blindspot import qcam_overlay as q


def _qcam(path, frames=40, w=526, h=330):
  import av
  c = av.open(str(path), 'w', format='mpegts')
  s = c.add_stream('libx264', rate=20)
  s.width, s.height, s.pix_fmt = w, h, 'yuv420p'
  for n in range(frames):
    f = av.VideoFrame.from_ndarray(np.full((h, w, 3), (n * 5) % 255, np.uint8), format='rgb24')
    f.pts, f.time_base = n, Fraction(1, 20)
    c.mux(s.encode(f))
  c.mux(s.encode(None))
  c.close()
  return path


def _msg(which, t, **fields):
  m = types.SimpleNamespace(logMonoTime=t, which=lambda: which)
  setattr(m, which, types.SimpleNamespace(**fields))
  return m


def test_reads_a_segments_data_and_lines_it_up_with_the_frames():
  ns = types.SimpleNamespace
  msgs = [
    _msg('clocks', 0, wallTimeNanos=int(1_796_400_000e9)),
    _msg('qNarrowRoadEncodeIdx', 5, frameId=0, timestampEof=1_000),
    _msg('selfdriveState', 10, alertText1='Changing Lanes', experimentalMode=True),
    _msg('carControl', 20, actuators=ns(accel=0.6, torque=-0.3), latActive=True, longActive=True),
    _msg('controlsState', 30, lateralControlState=ns(which=lambda: 'pidState', pidState=ns(steeringAngleDesiredDeg=-6.5))),
    _msg('carState', 100, vEgo=21.5, steeringAngleDeg=-7.0, aEgo=1.18, vCruise=104.6, cruiseState=ns(speed=0.0),
         steeringPressed=True, gasPressed=False, brakePressed=False),
    _msg('qNarrowRoadEncodeIdx', 105, frameId=1, timestampEof=50_000_000),
  ]
  tr = q.read_track(msgs, 'seg--3')
  s = tr.at(60_000_000)
  assert s.alert == 'Changing Lanes' and s.experimental and s.steer_target == -6.5 and s.torque == -0.3
  assert round(s.v_ego * q.MS_TO_MPH) == 48 and s.wall is not None
  assert tr.frame_times == [1_000, 50_000_000]


def test_renders_the_video_with_the_panel_beside_it(tmp_path):
  import av
  src = _qcam(tmp_path / 'qcamera.ts')
  tr = q.Track(times=[0], samples=[q.Sample(v_ego=21.5, v_cruise=104.6, steer_actual=-7.0, steer_target=-6.5, torque=-0.3,
                                             accel_cmd=0.6, long_active=True, alert='Changing Lanes', experimental=True)],
               name='0000008f--9a85--3')
  out = tmp_path / 'out.mp4'
  assert q.render([(src, tr), (src, None)], out)
  with av.open(str(out)) as c:
    st = c.streams.video[0]
    frames = list(c.decode(st))
    assert (st.codec_context.width, st.codec_context.height) == (526 + q.PANEL_W, 330 + q.HEADER_H)
    assert len(frames) == 80  # both minutes, one after the other
  img = frames[0].to_image()
  assert img.getpixel((526 + q.PANEL_W // 2, q.HEADER_H + 28 + 34)) != (0, 0, 0)  # the panel's wheel is drawn


def test_the_wheel_turns_left_for_a_left_angle():
  left = q.panel(330, q.Sample(steer_actual=45.0))
  r, cx, cy = 34, q.PANEL_W // 2, 28 + 34
  dot_left = (round(cx - (r + 4) * 0.7071), round(cy - (r + 4) * 0.7071))
  assert left.getpixel(dot_left) == q.BLUE  # the top mark moved up-left
