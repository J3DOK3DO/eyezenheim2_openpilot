import json
import math

from openpilot.selfdrive.potholes import jolts, share

M = 180 / math.pi / jolts.EARTH_R  # 1 m of latitude
NOW = 1_800_000_000.0
DAY = 86400.0


def _j(lat, drive, v, t=NOW - DAY, bearing=0):
  return {'lat': lat, 'lon': -93.0, 'bearing': bearing, 'drive': drive, 'v': v, 'peak': 6.0, 't': t}


def test_only_confirmed_recent_freeway_spots_are_shared():
  js = [_j(45.0, 'a', 29.0), _j(45.0 + 3 * M, 'b', 27.0),  # freeway, 2 drives: shared
        _j(45.01, 'a', 11.0), _j(45.01, 'b', 12.0),  # a neighborhood street (25 mph): never
        _j(45.02, 'a', 30.0),  # freeway, felt once: not yet
        _j(45.03, 'a', 30.0, t=NOW - 90 * DAY), _j(45.03, 'b', 30.0, t=NOW - 80 * DAY)]  # not hit for 80 days: faded
  out = share.freeway_spots(js, now=NOW)
  assert len(out) == 1
  s = out[0]
  assert abs(s['lat'] - 45.0) < 1e-4 and s['drives'] == 2 and set(s) == {'lat', 'lon', 'bearing', 'drives', 'worst', 'day'}


def test_other_commas_spots_warn_but_not_our_own_file_twice(tmp_path):
  share.write_own([{'lat': 45.0, 'lon': -93.0, 'bearing': 0, 'drives': 3, 'worst': 7.0, 'day': '2027-01-01'}],
                  tmp_path / 'spots_friend.json')
  share.write_own([{'lat': 46.0, 'lon': -93.0, 'bearing': 0, 'drives': 2, 'worst': 5.0, 'day': '2027-01-01'}],
                  tmp_path / 'spots_mine.json')
  (tmp_path / 'spots_broken.json').write_text('{"spots": [')
  others = share.load_shared(tmp_path, own_id='mine')
  assert len(others) == 1 and len(others[0].drives) == 3
  w = jolts.Warner(others)  # felt on 3 drives by the friend: warns us before we've ever hit it
  hits = []
  for k in range(150):
    hits += w.update(45.0 - 300 * M + 2.7 * k * M, -93.0, 0.0, 27.0)
  assert len(hits) == 1


def test_sync_uploads_ours_then_downloads_everyones(tmp_path):
  jp = tmp_path / 'jolts.jsonl'
  for d in ('a', 'b'):
    jolts.write_jolt(jolts.Jolt(45.0, -93.0, 0.0, 29.0, 6.0, d, time=NOW), jp)
  conf = tmp_path / 'rclone.conf'
  conf.write_text('[gdrive]\ntype = drive\n\n[potholes]\ntype = drive\nscope = drive\n')
  calls = []
  ok, n = share.sync(run=lambda cmd: calls.append(cmd) or 0, jolts_path=jp, share_dir=tmp_path / 'shared',
                     id_path=tmp_path / 'id', config=conf)
  sid = (tmp_path / 'id').read_text().strip()
  assert ok and n <= 1 and len(sid) == 8
  assert calls[0][1] == 'copyto' and calls[0][3] == f'potholes:spots_{sid}.json'  # the shared folder is its root
  assert calls[1][1:4] == ['copy', 'potholes:', str(tmp_path / 'shared')] and 'spots_*.json' in calls[1]
  assert json.loads((tmp_path / 'my_shared_spots.json').read_text())['version'] == 1
  assert share.device_id(tmp_path / 'id') == sid  # the same id every time


def test_where_the_shared_files_are(tmp_path):
  conf = tmp_path / 'rclone.conf'
  assert share.share_path(conf) is None  # rclone not set up
  conf.write_text('[gdrive]\ntype = drive\nscope = drive.file\n')
  assert share.share_path(conf) == 'gdrive:pothole-map'  # dashcam remote only: ours goes up, others' aren't visible
  conf.write_text('[gdrive]\ntype = drive\n\n[potholes]\ntype = drive\n')
  assert share.share_path(conf) == 'potholes:'
