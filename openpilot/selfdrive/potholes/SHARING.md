# Shared pothole map for comma

Your comma can feel potholes. Its motion sensor notices the sharp jolt when a wheel hits one, and it saves where that
happened. After a rough spot shows up on two of your drives, the comma warns you before you reach it (about 7 seconds
ahead on surface streets, 5 on the freeway):
the narrator voice says **"Pothole ahead."** and a caption shows on screen.

With sharing turned on, a few commas pool their potholes in one Google Drive folder. Then you get warned about a
pothole someone else found, before your first time over it.

## What gets shared (and what doesn't)

Shared:
- **Only spots felt on 2 or more drives.** A one-off bump isn't shared.
- **Nothing near where you park.** The comma notes where each of your drives starts and ends: home, work, a
  friend's place. Nothing within **half a mile (800 m)** of any of those places is ever shared, on any drive. Those
  places stay on your comma and are never uploaded.
- **Only drives with a known start and end.** Anything recorded before sharing was set up, or a drive where the
  comma lost power before it noted where it ended, is never shared.
- **Only spots hit in the last 60 days.** Once a pothole has been fixed, it drops off the map.
- For each spot: its location, which direction, how many drives, how hard the hit was, and the day it was last hit.

Never shared: your routes, your trips, times of day, or anything else from the comma. Your file is named with a
random ID, not your comma's ID or your name.

The warnings never steer or brake the car. They're voice and screen only.

## What you need

- A comma running this fork: `installer.comma.ai/eyezenheim2/planted_steering2`. If you're already on your own fork,
  merge the `selfdrive/potholes` commits into it.
- A Google account, plus access to the shared **pothole-map** folder. Ask the folder's owner to add you as an Editor.
- rclone on the comma, set up as described below. This takes about 20 minutes, once.
- SSH access to your comma.

## Setup

### 1. Get access to the folder

Ask the owner to share **pothole-map** with your Google account as an **Editor**. Then open it from
"Shared with me" in Google Drive and copy the **folder ID**. That's the last part of the address in your
browser, after `/folders/`:

```
https://drive.google.com/drive/folders/1AbCdEfGhIjKlMnOpQrStUvWxYz
                                       └──────── folder ID ───────┘
```

*Owner:* use the pothole-map folder that already holds your comma's `spots_….json` file. Share it with each person
as an Editor.

### 2. Make your own Google client ID (about 10 minutes)

Follow https://rclone.org/drive/#making-your-own-client-id. At console.cloud.google.com:

1. Create a new project and enable the **Google Drive API**.
2. Set up the OAuth consent screen as **External**.
3. Under **Data Access**, add the scope `https://www.googleapis.com/auth/drive`. The comma needs this to read the
   other people's files in the shared folder.
4. Go to Clients → Create client → **Desktop app**, and copy the client ID and secret.
5. Go to Audience → **Publish app**. If you leave it in Testing, the sign-in expires every week and sharing stops.
   If "Publish" is greyed out, add a home page and privacy link under Branding (a GitHub URL works for a personal
   app).

If you already set this up for the dashcam upload, reuse that project and just add the `drive` scope from step 3.

### 3. Make the `potholes` remote on your PC

Install rclone (https://rclone.org/install/). On Windows, unzip it and open a terminal in that folder. Then run:

```
rclone config
```

Choose these options:
- `n` (new remote), and name it **`potholes`**
- Storage: **drive**
- client_id / client_secret: paste the values from step 2
- Scope: **1** (`drive`, full access)
- service_account_file: leave empty
- Edit advanced config: **y**, then set **root_folder_id** to the folder ID from step 1. Leave everything else at
  its default.
- Use web browser to authenticate: **y**. Sign in with the Google account the folder was shared with. On the
  "unverified app" warning, choose Advanced → Go to rclone. It's your own app.

`root_folder_id` locks this remote to the pothole-map folder: the comma can't see anything else in your Drive.

Check it from your PC:

```
rclone lsf potholes:
```

It should list the `spots_….json` files that are already in the folder.

### 4. Put rclone on the comma

If rclone is already on the comma (from the dashcam upload), skip to copying the config.

Over SSH on the comma, run:

```
mkdir -p /data/rclone && cd /data/rclone
curl -LO https://downloads.rclone.org/rclone-current-linux-arm64.zip
python3 -c "import zipfile; z = zipfile.ZipFile('rclone-current-linux-arm64.zip'); n = [x for x in z.namelist() if x.endswith('/rclone')][0]; open('rclone', 'wb').write(z.read(n))"
chmod +x rclone && rm rclone-current-linux-arm64.zip
```

Then copy your rclone.conf to the comma (`rclone config file` on the PC shows where it is). On Windows:

```
scp -i "%USERPROFILE%\.ssh\comma_ed25519" "%APPDATA%\rclone\rclone.conf" comma@COMMA_IP:/data/rclone/rclone.conf
```

Replace `COMMA_IP` with your comma's IP address, then run `chmod 600 /data/rclone/rclone.conf` on the comma.

The file holds your Google sign-in. Never put it in the openpilot folder, in a commit, or in a message.

### 5. Turn it on

On the comma, go to **Settings → Developer** and turn on both **pothole map** and **share potholes**. You can also
do this from sunnylink.

### 6. Check it

```
cd /data/openpilot
python -m openpilot.selfdrive.potholes.share now
```

You should see `synced`, how many spots you share, and how many came from other commas. Your file `spots_<id>.json`
now appears in the shared folder. It starts out tiny, because spots get added as your drives confirm them.

## Fixed potholes clear themselves

Drive right over a known pothole **3 times in a row without a jolt**, and the comma decides it's been fixed and stops
warning about it. That applies to spots it felt, your own reports, and spots from other commas (those are only
ignored on your comma; they fade out of the owner's file within 60 days anyway). A pass only counts when you drive
right over it: missing it in the next lane doesn't count.

These start the count over:
- **A jolt there:** it's still there.
- **Steering around it yourself,** or the car swinging off the lane's center in the last few seconds before it. You
  most likely dodged it because it's still there. (openpilot itself never steers around potholes.)

These don't count either way:
- **A lane change,** with the blinker on, right there.
- **No lane lines visible.** The comma can't tell whether you were centered.

If a pothole really was fixed, just drive straight over it three times and it clears. Speed bumps never clear this
way, because crossed slowly they may not jolt hard enough. Clear those by hand (`fixed` / `fixed-near`, below).

## Quiet around home

Within a quarter mile of anywhere your drives start or end (home, work, wherever you park), the comma doesn't record
jolts or warn about potholes: the driveway, the garage and your street's speed bumps kept getting "Pothole ahead.".
Your own reports there still warn. Sharing stays further out still: nothing within half a mile is shared.

## Report one yourself

Know a pothole or speed bump the comma hasn't felt yet? Report it, and it warns you from your next drive:

1. In Google Maps, long-press the spot. The coordinates show at the top, for example `45.012345, -93.012345`. Tap
   them to copy.
2. Over SSH on the comma, run:
   ```
   cd /data/openpilot
   python -m openpilot.selfdrive.potholes.jolts report 45.012345 -93.012345
   ```
   - For a speed bump, add `--bump`.
   - If it only matters one way (one side of a divided road), add `--heading 90`. Use 0 for north, 90 for east,
     180 for south and 270 for west.
   - Add `--note "by the school"` to remember what it is.
3. Check it with `python -m openpilot.selfdrive.potholes.jolts reports`. Remove one with `unreport 2`, using its
   number from that list.

With sharing on, your report goes to the shared folder at the start of your next drive, unless it's within half a mile
of where you park, and everyone else gets it on their next drive after that.

## Commands (on the comma)

```
cd /data/openpilot
python -m openpilot.selfdrive.potholes.jolts list --min-drives 1   # everything your comma has felt
python -m openpilot.selfdrive.potholes.jolts list                  # spots felt on 3+ drives (these warn)
python -m openpilot.selfdrive.potholes.jolts export /data/media/0/potholes/spots.kml   # open in Google My Maps
python -m openpilot.selfdrive.potholes.jolts report LAT LON        # report a pothole yourself (--bump: a speed bump;
                                                                   #   --heading 90: only going east)
python -m openpilot.selfdrive.potholes.jolts reports               # your reports; unreport N removes one
python -m openpilot.selfdrive.potholes.jolts fixed N               # pothole N (from `list`) was fixed: forget it
python -m openpilot.selfdrive.potholes.jolts fixed-near LAT LON    # forget everything within 50 m (--radius 200: more)
python -m openpilot.selfdrive.potholes.share now                   # sync with the shared folder now
python -m openpilot.selfdrive.potholes.share status                # what's been downloaded
```

Your own reports warn from the next drive, with no need to hit them twice. With sharing on, they're shared too, under
the same rules: never within half a mile of where you park, and for 60 days from when you reported them.

The comma also syncs by itself at the start of each drive, in the background. The files are tiny, so a phone
hotspot is fine.

## Troubleshooting

- **"no [potholes] remote"**: the comma's rclone.conf doesn't include the `potholes` remote. Copy the updated
  rclone.conf from your PC again (step 4).
- **"sync failed"**: there's no internet, the sign-in expired (the app was left in Testing, see step 2), or the
  folder ID in `root_folder_id` is wrong. On the PC, run `rclone lsf potholes:` to test.
- **No warnings yet**: a spot only warns after it's been felt on 3 drives (yours or someone else's). Warnings play on
  the narration voice, so check that the voice isn't muted (tap the speaker icon by the speedometer).
- **Speed bumps**: the comma tells them apart from potholes (you slow down for them, cross them slowly, and the car
  is pushed up first rather than dropping), and says "Speed bump ahead." with a hump on the sign instead. The ones
  near home are never shared.
