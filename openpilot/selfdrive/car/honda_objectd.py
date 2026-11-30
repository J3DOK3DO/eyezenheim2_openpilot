#!/usr/bin/env python3
"""Decode the 11th-gen Accord's tracked-object list for the UI only.

The car's driver-assist bus (panda bus 1, CAN FD) carries 16 object slots at 0x062..0x080, 64 bytes each, ~15 Hz.
Fields reverse-engineered from drive logs (see the commit message for how each was checked):
  byte 4      object id (stable for the life of a track)
  bytes 6-7   distance: low 12 bits, little-endian, 0.053 m/unit, camera frame; the top nibble is a status flag
              (1 = normal track). Fitted against the camera lead on 9 drive logs: lead_x = 0.05298*raw - 0.15
              (470 matched samples, 1.5 m residual). The earlier 0.00625 m/unit over all 16 bits squeezed every object
              into 26-45 m, so nothing ever came alongside.
  bytes 8-9   lateral, little-endian, centre 0x6000, 0.01 m/unit, left positive (r = -1.00 against the camera lead)
  bytes 10-11 relative speed, little-endian, centre 0x600, roughly 0.096 m/s per unit (r = 0.87 against the rate of
              change of the corrected distance; approximate, the UI derives speed from distance instead)
A zero distance means the slot is empty.

Traffic Sign Recognition: the car's camera sends the recognised sign on bus 2, 0x35E, byte 2
(also mirrored on bus 1, 0x750 byte 6). Observed: 121 while approaching both stop signs of a drive, 125 with no sign,
107 / 101 on a highway / city road (probably speed limits, unconfirmed).

This only feeds the UI's top view, published on customReservedRawData1. It never reaches radard,
lead selection or longitudinal control, so driving behaviour is unchanged.
Payload: header (uint8 version=2, uint8 tsr_code), then repeated little-endian records of
(uint8 id, float32 dist_m, float32 lat_left_m, float32 vrel_mps).
The planner also reads tsr_code, only to confirm a stop sign before turning a rolling stop into a full stop.

Wipers: the wiper stalk is STALK_STATUS.WIPER_SWITCH (bus 0, 0x374, byte 6 bits 4-5; 0 = off, 1 = intermittent,
higher = low/high). Seen in drive log 00000006--1d1e672ad5/5 (rain): 1 the whole drive until switched off, while
STALK_STATUS_2.WIPERS (0x37B) pulsed once per sweep, every ~11 s. With the stalk on for WIPER_HOLD seconds this sets
the WetRoads param (if the WetRoadsAuto toggle is on), which stays on until the next reboot (roads stay wet after the wipers stop). A single mist wipe or
washer spray doesn't move the stalk into a running position, so it doesn't count.
"""
import struct

from openpilot.cereal import messaging
from openpilot.common.params import Params
from openpilot.common.swaglog import cloudlog

OBJ_BUS = 1
OBJ_ADDRS = set(range(0x062, 0x082, 2))
DIST_MASK, DIST_SCALE = 0x0FFF, 0.053
LAT_CENTRE, LAT_SCALE = 0x6000, 0.01
VREL_CENTRE, VREL_SCALE = 0x600, 0.096
MAX_LAT = 15.0  # m; some slots carry other encodings with nonsense lateral values, drop those
MAX_DIST = 210.0
TRIGGER_ADDR = 0x080  # last slot of the cycle: publish once per full sweep
RECORD = struct.Struct('<Bfff')
HEADER = struct.Struct('<BB')
PAYLOAD_VERSION = 2
TSR_BUS, TSR_ADDR, TSR_BYTE = 2, 0x35E, 2
TSR_NONE = 125
WIPER_BUS, WIPER_ADDR, WIPER_BYTE, WIPER_SHIFT = 0, 0x374, 6, 4
WIPER_HOLD = 3.0  # s the stalk must stay in a running position


class WiperWatch:
  """True once the wiper stalk has been in a running position for WIPER_HOLD seconds."""
  def __init__(self):
    self.on_since: float | None = None
    self.wet = False

  def update(self, dat: bytes, t: float) -> bool:
    """dat: a STALK_STATUS frame, t: its time in seconds. Returns True only on the update that turns wet mode on."""
    if self.wet or len(dat) <= WIPER_BYTE:
      return False
    if (dat[WIPER_BYTE] >> WIPER_SHIFT) & 0x3:
      if self.on_since is None:
        self.on_since = t
      if t - self.on_since >= WIPER_HOLD:
        self.wet = True
        return True
    else:
      self.on_since = None
    return False


def decode(dat: bytes):
  if len(dat) < 12:
    return None
  raw_dist = dat[6] | dat[7] << 8
  if raw_dist == 0 or raw_dist >> 12 != 1:  # empty slot, or a status other than a normal track
    return None
  dist = (raw_dist & DIST_MASK) * DIST_SCALE
  lat = ((dat[8] | dat[9] << 8) - LAT_CENTRE) * LAT_SCALE
  vrel = ((dat[10] | dat[11] << 8) - VREL_CENTRE) * VREL_SCALE
  if not (0.5 < dist < MAX_DIST) or abs(lat) > MAX_LAT:
    return None
  return dat[4], dist, lat, vrel


def main():
  can_sock = messaging.sub_sock('can', conflate=False, timeout=100)
  pm = messaging.PubMaster(['customReservedRawData1'])
  slots: dict[int, tuple] = {}
  tsr_code = TSR_NONE
  params = Params()
  wipers = WiperWatch()
  wipers.wet = params.get_bool("WetRoads")  # already set this boot: nothing to do
  cloudlog.info("honda_objectd: started")

  while True:
    for msg in messaging.drain_sock(can_sock, wait_for_one=True):
      publish = False
      for c in msg.can:
        if c.src == WIPER_BUS and c.address == WIPER_ADDR:
          if not wipers.wet and params.get_bool("WetRoadsAuto") and wipers.update(bytes(c.dat), msg.logMonoTime / 1e9):
            params.put_bool("WetRoads", True)
            cloudlog.event("honda_objectd: wipers on, wet roads mode until reboot")
          continue
        if c.src == TSR_BUS and c.address == TSR_ADDR:
          dat = bytes(c.dat)
          if len(dat) > TSR_BYTE:
            tsr_code = dat[TSR_BYTE]
          continue
        if c.src != OBJ_BUS or c.address not in OBJ_ADDRS:
          continue
        obj = decode(bytes(c.dat))
        if obj is None:
          slots.pop(c.address, None)
        else:
          slots[c.address] = obj
        publish |= c.address == TRIGGER_ADDR
      if publish:
        out = messaging.new_message(None, valid=True)
        out.customReservedRawData1 = HEADER.pack(PAYLOAD_VERSION, tsr_code) + b''.join(RECORD.pack(*o) for o in slots.values())
        pm.send('customReservedRawData1', out)


if __name__ == "__main__":
  main()
