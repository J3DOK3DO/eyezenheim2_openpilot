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


def test_port_peripherals(tmp_path):
  from openpilot.common.hardware.usb import port_peripherals
  real = tmp_path / "devices"
  devs = tmp_path / "bus"
  devs.mkdir()

  def add(name, ctrl, vid, pid):
    d = real / ctrl / "xhci-hcd.0.auto" / name
    d.mkdir(parents=True)
    (d / "idVendor").write_text(f"{vid:04x}\n")
    (d / "idProduct").write_text(f"{pid:04x}\n")
    (devs / name).symlink_to(d)

  add("usb3", "a600000.ssusb", 0x1d6b, 0x0002)  # root hub of the USB-C port
  add("1-1", "a800000.ssusb", 0x2c7c, 0x6007)  # the modem inside the comma
  assert port_peripherals(devs) == []
  add("3-1", "a600000.ssusb", 0x0bda, 0x5411)  # hub on the port
  add("3-1.1", "a600000.ssusb", 0x0c45, 0x636b)  # webcam behind it
  assert [p.name for p in port_peripherals(devs)] == ["3-1", "3-1.1"]
  add("3-1.2", "a600000.ssusb", 0xadd1, 0x0001)  # a chestnut doesn't count
  assert [p.name for p in port_peripherals(devs)] == ["3-1", "3-1.1"]
