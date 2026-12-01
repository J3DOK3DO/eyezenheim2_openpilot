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
