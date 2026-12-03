from openpilot.selfdrive.ui.mici.onroad.blindspot_indicator import DONE, NO_VIDEO, OFF, RECORDING, classify


def st(state, age=0.2, last=0.2, frames=10, now=1000.0):
  return {'state': state, 'time': now - age, 'frames': frames, 'last_frame_age': last, 'reconnects': 0}


def test_recording_blinks_only_while_video_flows():
  assert classify(None, 1000.0)[0] == OFF
  assert classify(st('recording'), 1000.0)[0] == RECORDING
  assert classify(st('recording', last=None), 1000.0)[0] == NO_VIDEO  # started, no frame yet
  assert classify(st('recording', last=5.0), 1000.0)[0] == NO_VIDEO  # camera stopped sending
  assert classify(st('reconnecting'), 1000.0)[0] == NO_VIDEO


def test_dead_recorder_and_endings():
  assert classify(st('recording', age=10.0), 1000.0) == (NO_VIDEO, "Blind-spot cam: recorder not running")
  assert classify(st('failed'), 1000.0)[0] == NO_VIDEO
  assert classify(st('done', frames=1200), 1000.0) == (DONE, "Blind-spot cam saved 1200 frames")
  assert classify(st('done', age=30.0), 1000.0)[0] == OFF
  assert classify(st('recording', age=3600.0), 1000.0)[0] == OFF  # an old leftover file doesn't nag forever


def test_done_message_names_the_card():
  st = {'state': 'done', 'time': 100.0, 'frames': 42, 'storage': 'card'}
  assert classify(st, 101.0) == (DONE, "Blind-spot cam saved 42 frames to card")


def test_done_message_video():
  st = {'state': 'done', 'time': 100.0, 'frames': 0, 'storage': 'internal', 'video_s': 330.0}
  assert classify(st, 101.0) == (DONE, "Blind-spot cam saved 6 min of video")


def test_parked_shows_no_icon():
  from openpilot.selfdrive.ui.mici.onroad.blindspot_indicator import PARKED
  st = {'state': 'parked', 'time': 100.0, 'frames': 10, 'last_frame_age': 0.1}
  assert classify(st, 100.5) == (PARKED, "")


def test_a_letter_for_each_camera():
  from openpilot.selfdrive.ui.mici.onroad.blindspot_indicator import camera_letters
  assert camera_letters(None) == []
  assert camera_letters({'state': 'recording'}) == []  # one camera: just the icon
  status = {'cams': {'rear': 0.1, 'right': None, 'left': 9.0}}
  assert camera_letters(status) == [('L', False), ('R', False), ('B', True)]
  assert camera_letters({'cams': {'left': 0.0, 'right': 0.2}}) == [('L', True), ('R', True)]


def test_drops_label():
  from openpilot.selfdrive.ui.mici.onroad.blindspot_indicator import drops_label
  assert drops_label(None) is None
  assert drops_label({'drops': 0}) is None
  assert drops_label({'drops': 1}) == "1 drop"
  assert drops_label({'drops': 3}) == "3 drops"
  assert drops_label({'drops': 'x'}) is None


def test_storage_tag():
  from openpilot.selfdrive.ui.mici.onroad.blindspot_indicator import storage_tag
  assert storage_tag({'storage': 'internal'}) is None
  assert storage_tag({'storage': 'card'}) == ("SD", False)
  assert storage_tag({'storage': 'card', 'full': True}) == ("SD FULL", True)
  assert storage_tag({'storage': 'internal', 'full': True}) == ("FULL", True)
