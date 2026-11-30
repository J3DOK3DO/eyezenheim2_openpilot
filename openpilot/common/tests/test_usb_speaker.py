from openpilot.common.hardware.usb import usb_playback_cards, usb_speaker_present


def test_usb_speaker_present(tmp_path):
  cards = tmp_path / "cards"
  cards.write_text(" 0 [sdm845tavilsnd]: sdm845-tavil-s - sdm845-tavil-snd-card\n")
  (tmp_path / "card0" / "pcm0p").mkdir(parents=True)
  assert not usb_speaker_present(cards)
  cards.write_text(cards.read_text() + " 1 [Device         ]: USB-Audio - USB Audio Device\n")
  (tmp_path / "card1" / "pcm0p").mkdir(parents=True)
  assert usb_speaker_present(cards)
  assert not usb_speaker_present(tmp_path / "missing")


def test_webcam_microphone_is_not_a_speaker(tmp_path):
  cards = tmp_path / "cards"
  cards.write_text(" 0 [sdm845tavilsnd]: sdm845-tavil-s - sdm845-tavil-snd-card\n" +
                   " 2 [Camera         ]: USB-Audio - USB 2.0 Camera\n")
  (tmp_path / "card2" / "pcm0c").mkdir(parents=True)  # capture only
  assert not usb_speaker_present(cards)
  cards.write_text(cards.read_text() + " 1 [Device         ]: USB-Audio - USB Composite Device\n")
  (tmp_path / "card1" / "pcm0p").mkdir(parents=True)
  assert usb_playback_cards(cards) == [1]
