# Map stops, learned stops and lights, hold spots, braking recorder

Everything here runs in `map_stopsd` (once a second, onroad) and `stop_line_assist` (in the longitudinal planner).
It only ever **adds braking or holds back speeding up**: the car always does the lower of what the model asks and what
this asks, so it can never make the car faster or stop later than the model would.

Needs **Experimental Mode** and **Stop Line Assist** on. Commands below run on the comma from `/data/openpilot`.

| Toggle (Developer settings / sunnylink) | Param | Default | What |
|---|---|---|---|
| map stop signs / Map Stop Signs | `MapStopSigns` | off | map stops, your stops, lights, hold spots |
| learn stops / Learn Stop Signs and Lights | `LearnStopSigns` | on | learn stop signs and lights as you drive (needs map stop signs) |
| record my braking / Record My Braking | `RecordBrakingHabits` | on | note how you brake for stops (works without map stop signs) |
| ease off for curves / Ease Off for Curves | `CurveSpeedLimit` | on | slow before bends (map road shape needs map stop signs) |

All files are in `/data/media/0/osm_stops/`.

---

## 1. Map tiles (OpenStreetMap)

The road shapes, stop signs and traffic signals around you come from OpenStreetMap, in tiles of 0.02° (~2 km), fetched
from the Overpass servers while you drive (any internet, a phone hotspot is fine: tiles are small) and kept a month.
If `overpass-api.de` is busy or down, two other Overpass servers are tried.

```
python -m openpilot.selfdrive.controls.lib.map_stops fetch                      # tiles around all your stops, now
python -m openpilot.selfdrive.controls.lib.map_stops fetch LAT LON [LAT LON ...]  # around these points
python -m openpilot.selfdrive.controls.lib.map_stops fetch --force               # download again even if cached
nohup python -u -m openpilot.selfdrive.controls.lib.map_stops fetch > /tmp/fetch.log 2>&1 &   # in the background
```

Each tile prints `N roads, N stop signs, N signals`, or `FAILED:` with every server's reason. "At capacity" / timeouts
mean the servers are busy (common at night): run it again later. Tiles: `<lat>_<lon>.json`.

Without tiles, map stop signs from OpenStreetMap aren't known, but **your own stops, lights and hold spots still work**:
they're looked for along the driving model's path ahead (~200 m, follows bends), else straight ahead.

## 2. The slowdown toward a stop sign

Coming toward a known stop sign (from the map, or one of yours), like a driver does:

1. **Lift off** about 8 s before (−0.35 m/s², about what letting go of the pedal gives).
2. **Steady braking** once a steady stop needs 1.0 m/s² (a relaxed stop), at most 1.8 if the stop showed up late.
3. Down to **~7 mph about 12 m before** the sign; then the stop itself (your own stop: one steady light brake to your
   mark, 1.5 m short of it).

**Downhill** (pitch from the comma's sensors, checked against GPS altitude): gravity pushes the car on (0.9 m/s² on a
9 % grade, more than lifting off slows it). Like a driver, it starts the final stop earlier but doesn't creep: on a
10 % hill it's at about 9 mph some 27 m out (up to 15 m earlier than on the flat, scaled by the slope), then one long
gentle brake to the sign. It lifts off only when that just gets it there, never long before. Flat and uphill are unchanged.

**Coming in slowly** to one of your own stops (less than ~10 mph above that ~7 mph): no early lift-off. It keeps your
speed until a steady stop to your mark needs about 0.85 m/s², then makes one steady stop (at 15 mph that's ~28 m out,
about 15 s from 70 m instead of 20), so cars behind aren't left waiting.

Your own stops count only going **your way** (the heading you gave, within 60° on a mapped road, 45° without tiles),
so a cross street or the other direction never stops.

## 3. Your own stops

Stop signs the map doesn't have, or the car's camera misses (around a bend, over a hill):

```
python -m openpilot.selfdrive.controls.lib.map_stops add LAT LON BEARING "note"
python -m openpilot.selfdrive.controls.lib.map_stops list
python -m openpilot.selfdrive.controls.lib.map_stops remove N          # N from the list
```

`BEARING` is your heading when you get there (0 = north, 90 = east, 180 = south, 270 = west). Put the point where
you'd stop (the line). File: `my_stops.json`. Picked up while driving, no reboot needed.

## 4. Learned stop signs and traffic lights

With **learn stops** on:

- **Stop sign:** a full stop right after the car's camera saw a stop sign (within 150 m), after really driving (not
  creeping in a queue), no car stopped close in front, no traffic light on the map nearby, a good GPS fix.
- **Traffic light:** waiting 5 s to 4 min **first in line** (no car close in front), no stop sign seen, then moving
  off. The spot is where you stood, so a stop you corrected by hand teaches the right line. Who braked doesn't matter.

Each one counts once per drive; seen on **2 different drives** at the same spot (15 m) going the same way (30°), it's
saved: stop signs as your own stops (note `learned <date>`), lights in `my_lights.json`. Until then it's a candidate
(`learned_stops.json`, `learned_lights.json`), which does nothing. `list` shows all of it.

```
python -m openpilot.selfdrive.controls.lib.map_stops remove-light N
```

**At a learned light** the model still sees the red and starts the stop; once it plans a full stop within 25 m of your
line and you're within 35 m, the stop is held at **your line** (never past the model's own point), and let go the
moment the model plans to speed up (green).

## 5. Hold-speed spots

A point where the car shouldn't speed up on the way to it, e.g. a hill before a turn. For the last `--before` m
(default 150) up to the point, going your way, it keeps the speed you have (at most 0 m/s²), eased in gently; slowing
down (for the turn) is never held back. Past the point, the model's speed-up comes back gently.

With `--max-mph`, it also eases down to that speed on the way in (gently, from before the zone, so it's there when the
zone starts), may speed up to it gently (at most 0.3 m/s²) if below, and never goes past it, e.g. 20 mph up a curvy hill.

For a long or winding stretch, give a start point with `--from LAT LON BEARING` (where the hold should begin and your
heading there): it's on from passing that point, going that way, until you reach the point, turn off the route, or
pass it. It doesn't need to see the point ahead, so it works around any number of bends, with or without map tiles.

```
python -m openpilot.selfdrive.controls.lib.map_stops add-hold LAT LON BEARING "note" --before 150
python -m openpilot.selfdrive.controls.lib.map_stops add-hold LAT LON BEARING "note" --before 150 --max-mph 20
python -m openpilot.selfdrive.controls.lib.map_stops add-hold LAT LON BEARING "note" --from LAT LON BEARING --max-mph 13
python -m openpilot.selfdrive.controls.lib.map_stops remove-hold N
```

File: `my_holds.json`.

## 6. Easing off for curves

Under ~56 mph, it slows before a bend so the sideways force stays under 1.5 m/s² (relaxed driving), and doesn't speed
up into it. The bend comes from the **map's road shape** when there's a tile (seen up to ~300 m ahead, even over a
crest, so the easing off starts early and stays gentle, at most 1.5 m/s²), else from the **model's path**, which sees
bends later (~30 m), so then it brakes at most 1.0 m/s², and in a bend you're already in (or a turn you're finishing)
it only keeps the car from speeding up. It never adds speed; freeways (faster than 56 mph) are left alone.

## 7. Braking recorder

With **record my braking** on, each stop **you** make on a surface road (openpilot's gas and brake off for the last
25 s, between ~13 and 50 mph, no car within 15 m when stopped) adds one line of numbers to `braking_habits.jsonl`:
your speed, where you let off the gas, where the slowdown and the brake press started, average / firmest / last-5-mph
braking, the slope, where, and whether it was a stop sign (camera), a light (waited 5 s+ first in line) or other.
No video; at most 5000 stops. Rescues of a late openpilot stop are left out (they aren't your habit).

```
python -m openpilot.selfdrive.controls.lib.habit_recorder           # summary: medians per kind, downhill
python -m openpilot.selfdrive.controls.lib.habit_recorder --raw     # every stop
python -m openpilot.selfdrive.controls.lib.habit_recorder --clear   # delete it all
```

The plan: once there are enough of your stops, they replace the fixed numbers in section 2 with yours.

## 8. Checking a drive

In the drive's logs (`rlog`), `map_stopsd` reports what it sees every 30 s (`tiles 3/4 cached, 10 own stops, on a road:
True, stop ahead: 123 m (mine:Maple St at 2nd) ...`) and every learned sighting; `stop_line_assist` logs each map
slowdown, downhill braking, lock-on to your stop, light stop and hold (`holding speed, hold spot 140 m ahead`).

## Files (`/data/media/0/osm_stops/`)

| File | What |
|---|---|
| `<lat>_<lon>.json` | map tiles |
| `my_stops.json` | your stops (added and learned) |
| `my_lights.json` | learned traffic lights (your line) |
| `my_holds.json` | hold-speed spots |
| `learned_stops.json`, `learned_lights.json` | candidates seen on one drive |
| `braking_habits.jsonl` | the braking recorder |

Code: `controls/map_stopsd.py`, `controls/lib/map_stops.py` (tiles, matching, CLI), `controls/lib/stop_learner.py`,
`controls/lib/habit_recorder.py`, `controls/lib/stop_line_assist.py` (what the car does).
