from openpilot.selfdrive.ui.mici.onroad.blindspot_indicator import SAVE_FAILED as FAILED, SAVE_HIDDEN as HIDDEN, SAVED, SAVING
from openpilot.selfdrive.ui.mici.onroad.blindspot_indicator import classify_save as classify


def test_classify():
  assert classify(None, 10.0) == (HIDDEN, "")
  assert classify({'state': 'saving', 'time': 100.0}, 105.0) == (SAVING, "Saving video")
  assert classify({'state': 'saving', 'time': 100.0}, 130.0)[0] == HIDDEN  # the joiner died
  assert classify({'state': 'saved', 'time': 100.0}, 105.0) == (SAVED, "Video saved")
  assert classify({'state': 'saved', 'time': 100.0}, 115.0)[0] == HIDDEN
  card = {'state': 'saved', 'time': 100.0, 'card_removable': True}
  assert classify(card, 160.0) == (SAVED, "Card safe to pull")
  assert classify(card, 230.0)[0] == HIDDEN
  assert classify({'state': 'failed', 'time': 100.0}, 105.0) == (FAILED, "Video kept in pieces")



def test_classify_sentry():
  from openpilot.selfdrive.ui.mici.layouts.video_save_icon import SENTRY, SENTRY_NO_CAM, classify_sentry
  rec = {'state': 'recording', 'time': 100.0, 'last_frame_age': 0.1, 'sentry': True}
  assert classify_sentry(rec, 101.0) == (SENTRY, "Sentry")
  assert classify_sentry({**rec, 'sentry': False}, 101.0)[0] == HIDDEN  # car on: the driving screen shows it
  assert classify_sentry({**rec, 'state': 'reconnecting', 'last_frame_age': None}, 101.0) == (SENTRY_NO_CAM, "Sentry: no camera")
  assert classify_sentry(rec, 110.0)[0] == HIDDEN  # recorder gone
