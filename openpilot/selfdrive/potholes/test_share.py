import json
import math

from openpilot.selfdrive.potholes import jolts, share

M = 180 / math.pi / jolts.EARTH_R  # 1 m of latitude
NOW = 1_800_000_000.0
DAY = 86400.0


def _j(lat, drive, v, t=NOW - DAY, bearing=0):
  return {'lat': lat, 'lon': -93.0, 'bearing': bearing, 'drive': drive, 'v': v, 'peak': 6.0, 't': t}


def _ends(*drives, home=(44.9, -93.0), work=(45.1, -93.0)):
  return {d: {'start': home, 'end': work} for d in drives}


def test_confirmed_recent_spots_on_any_road_are_shared():
  js = [_j(45.0, 'a', 11.0), _j(45.0 + 3 * M, 'b', 12.0), _j(45.0, 'c', 11.0),  # a city street, 3 drives: shared now
        _j(45.02, 'a', 30.0),  # felt once: not yet
        _j(45.03, 'a', 30.0, t=NOW - 90 * DAY), _j(45.03, 'b', 30.0, t=NOW - 80 * DAY),
        _j(45.03, 'c', 30.0, t=NOW - 80 * DAY)]  # not hit for 80 days: faded
  out = share.shareable_spots(js, _ends('a', 'b', 'c'), now=NOW)
  assert len(out) == 1
  s = out[0]
  assert abs(s['lat'] - 45.0) < 1e-4 and s['drives'] == 3 and set(s) == {'lat', 'lon', 'bearing', 'drives', 'worst', 'day', 'kind'}


def test_nothing_near_where_drives_start_or_end():
  home = (45.0, -93.0)
  js = [_j(45.0 + 300 * M, d, 10.0) for d in 'abx'] + [_j(45.0 + 2000 * M, d, 25.0) for d in 'abx']  # by home; 2 km on
  ends = {'a': {'start': home, 'end': (45.1, -93.0)}, 'b': {'start': (45.1, -93.0), 'end': home},
          'x': {'start': (45.1, -93.0), 'end': home}}
  out = share.shareable_spots(js, ends, now=NOW)
  assert len(out) == 1 and abs(out[0]['lat'] - (45.0 + 2000 * M)) < 1e-4
  # a drive that ended somewhere else hides that place too, for every drive's jolts
  ends['c'] = {'start': (45.1, -93.0), 'end': (45.0 + 2000 * M, -93.0)}
  assert share.shareable_spots(js, ends, now=NOW) == []


def test_drives_without_a_known_start_and_end_arent_shared():
  js = [_j(45.0, 'old1', 25.0), _j(45.0, 'old2', 25.0)]  # from before drive ends were noted
  assert share.shareable_spots(js, {}, now=NOW) == []
  assert share.shareable_spots(js, {'old1': {'start': (44.9, -93.0)}, 'old2': {'start': (44.9, -93.0)}}, now=NOW) == []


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
  for d in ('a', 'b', 'c'):
    jolts.write_jolt(jolts.Jolt(45.0, -93.0, 0.0, 29.0, 6.0, d, time=NOW), jp)
  conf = tmp_path / 'rclone.conf'
  conf.write_text('[gdrive]\ntype = drive\n\n[potholes]\ntype = drive\nscope = drive\n')
  calls = []
  for d in ('a', 'b', 'c'):
    jolts.write_end(d, 'start', 44.9, -93.0, tmp_path / 'ends.jsonl')
    jolts.write_end(d, 'end', 45.1, -93.0, tmp_path / 'ends.jsonl')
  ok, n = share.sync(run=lambda cmd: calls.append(cmd) or 0, jolts_path=jp, share_dir=tmp_path / 'shared',
                     id_path=tmp_path / 'id', ends_path=tmp_path / 'ends.jsonl', config=conf)
  sid = (tmp_path / 'id').read_text().strip()
  assert ok and n == 1 and len(sid) == 8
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


def test_drive_ends_survive_a_power_cut(tmp_path):
  last, ends = tmp_path / 'last.json', tmp_path / 'ends.jsonl'
  jolts.write_end('d1', 'start', 44.9, -93.0, ends)
  jolts.save_last_fix('d1', 45.05, -93.0, last)
  jolts.save_last_fix('d1', 45.1, -93.0, last)  # then the power went: no clean stop
  jolts.close_last_drive('d2', last, ends)  # the next drive starts
  assert jolts.read_ends(ends) == {'d1': {'start': (44.9, -93.0), 'end': (45.1, -93.0)}}
  assert not last.exists()


def test_your_reports_are_shared_too_but_not_near_where_you_park():
  home = (45.0, -93.0)
  ends = {'a': {'start': home, 'end': (45.1, -93.0)}}
  reports = [{'t': NOW - DAY, 'lat': 45.0 + 300 * M, 'lon': -93.0, 'kind': 'bump'},  # down the street from home
             {'t': NOW - DAY, 'lat': 45.05, 'lon': -93.0, 'kind': 'pothole', 'bearing': 90},  # 5 km away
             {'t': NOW - 90 * DAY, 'lat': 45.06, 'lon': -93.0, 'kind': 'pothole'}]  # reported 3 months ago
  out = share.shareable_spots([], ends, now=NOW, reports=reports)
  assert len(out) == 1 and out[0]['reported'] and out[0]['kind'] == 'pothole' and out[0]['bearing'] == 90
  assert out[0]['drives'] >= 2  # warns the others right away
  assert share.shareable_spots([], {}, now=NOW, reports=reports) == []  # where you park isn't known yet: nothing


def test_shared_spots_we_drove_over_smoothly_are_ignored(tmp_path):
  share.write_own([{'lat': 45.0, 'lon': -93.0, 'bearing': 0, 'drives': 3, 'worst': 7.0, 'day': '2027-01-01'},
                   {'lat': 45.1, 'lon': -93.0, 'bearing': 0, 'drives': 3, 'worst': 7.0, 'day': '2027-01-01'}],
                  tmp_path / 'spots_friend.json')
  cleared = tmp_path / 'cleared.jsonl'
  cleared.write_text(json.dumps({'t': 4e9, 'lat': 45.0, 'lon': -93.0, 'bearing': 0}) + '\n')
  out = share.load_shared(tmp_path, own_id='mine', cleared_path=cleared)
  assert [round(s.lat, 1) for s in out] == [45.1]


def test_someones_report_warns_even_from_an_older_version(tmp_path):
  share.write_own([{'lat': 45.0, 'lon': -93.0, 'bearing': None, 'drives': 2, 'worst': 0.0, 'day': '2027-01-01',
                    'kind': 'pothole', 'reported': True}], tmp_path / 'spots_friend.json')
  others = share.load_shared(tmp_path, own_id='mine')
  assert len(others[0].drives) >= jolts.WARN_MIN_DRIVES
