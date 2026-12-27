# copyparty → Immich bridge

A small standalone Docker service that auto-imports media uploaded to a
[copyparty](https://github.com/9001/copyparty) server into
[Immich](https://immich.app). Anything any device uploads to the watched
copyparty volume — phone, laptop, camera workflow — shows up in Immich
automatically, deduplicated by content checksum.

Designed to run next to the existing copyparty and Immich containers on the
same host (e.g. a Proxmox VM), sharing copyparty's data volume read-only.

## How it works

```
uploader ──► copyparty ──(xau event hook: JSON POST)──► bridge ──(Immich API)──► Immich
                 │                                        ▲
                 └── shared volume (read-only) ───────────┘  + periodic sweep
```

1. **Instant path** — copyparty's `xau` (execute-after-upload) event hook runs
   a tiny forked script that POSTs the upload's JSON (`ap`, `sz`, `mt`, …) to
   the bridge's `/hook` endpoint. Forked = uploads are never blocked, hook
   failures never hurt copyparty.
2. **Reliable path** — the bridge also sweeps the watched directory tree on
   startup and every `SWEEP_INTERVAL_SECONDS`, so files uploaded while the
   bridge was down (or before it existed) are still imported. `.hist`,
   dotfiles and in-progress `*.PARTIAL` uploads are excluded; files must be
   older than `MIN_FILE_AGE_SECONDS` so nothing is grabbed mid-write.
3. **Import** — for each candidate file the bridge:
   - checks the extension against Immich's own `GET /api/server/media-types`
     (so "compatible" always matches your Immich version; override with
     `INCLUDE_EXTENSIONS`),
   - streams a SHA-1 and asks `POST /api/assets/bulk-upload-check` — content
     already in Immich (e.g. already backed up by the phone app) is recorded
     as a duplicate and skipped,
   - otherwise uploads via `POST /api/assets` (with the `x-immich-checksum`
     header so a concurrent upload of the same bytes is also handled),
   - adds the asset to an album named after its folder (`ALBUM_FROM_FOLDER`, on by default; created on demand) and, optionally, one fixed album (`IMMICH_ALBUM_NAME`),
   - applies the post-import action (`keep` / `move` / `delete`, default `keep`),
   - records the outcome in a SQLite state DB (`/data/state.db`) so nothing is
     re-hashed or re-imported unless the file's size/mtime changes.
   Failures are retried on later sweeps, up to `MAX_ATTEMPTS` per file version.

## Setup

**Easiest: run the one-line installer in [INSTALL.md](INSTALL.md)** (finds your copyparty, builds and
starts the bridge, asks only for the Immich API key). The manual steps below are for reference.

1. Create an API key in Immich: **Account Settings → API Keys**.
2. Mount copyparty's data directory into the bridge **at the same container
   path** copyparty sees, read-only (see `docker-compose.example.yml`). If the
   paths must differ, set `PATH_MAP=/copyparty/prefix=/bridge/prefix`.
3. Mount `hook/immich_bridge_hook.py` into the copyparty container and add the
   event hook to copyparty's flags, globally:

   ```
   --xau f,j,t30,/hooks/immich_bridge_hook.py
   ```

   or per-volume (volflag): `-v /w/uploads:uploads:rw,ed:c,xau=f,j,t30,/hooks/immich_bridge_hook.py`

   Set `IMMICH_BRIDGE_URL=http://immich-bridge:8099` on the copyparty
   container. The hook is optional — without it imports simply wait for the
   next sweep.
4. `docker compose up -d --build` and watch `docker logs immich-bridge`.

## Configuration (environment variables)

| Variable | Default | Purpose |
|----------|---------|---------|
| `IMMICH_URL` | *(required)* | Immich server base URL, e.g. `http://immich-server:2283` |
| `IMMICH_API_KEY` / `IMMICH_API_KEY_FILE` | *(required)* | Immich API key (or a file containing it, for secrets) |
| `WATCH_DIRS` | *(required)* | Comma-separated directory paths (as mounted in the bridge) to watch |
| `PRIORITY_DIRS` | *(empty)* | Comma-separated folders **inside `WATCH_DIRS`** imported first (e.g. the folder the phone app uploads into). Everything else under `WATCH_DIRS` is still imported, just after. Empty = no preference |
| `PATH_MAP` | *(empty)* | `src=dst[,src=dst]` prefix rewrites from copyparty's paths to the bridge's |
| `SWEEP_INTERVAL_SECONDS` | `900` | Reconciliation sweep period; `0` = sweep once at startup only |
| `MIN_FILE_AGE_SECONDS` | `30` | Sweep ignores files modified more recently than this |
| `MAX_ATTEMPTS` | `5` | Retry budget per file version before giving up |
| `POST_IMPORT_ACTION` | `keep` | `keep`, `move` (to `MOVE_SUBDIR`), or `delete` — move/delete need a `rw` mount |
| `MOVE_SUBDIR` | `.imported` | Subfolder (next to the file) used by `move` |
| `ALBUM_FROM_FOLDER` | `true` | Add every imported file to an Immich album named after the folder it sits in (e.g. `Day 3 hike/IMG_1.jpg` → album `Day 3 hike`), created on demand. Only the immediate folder is used; hidden folders are ignored. `false` turns it off |
| `IMMICH_ALBUM_NAME` | *(empty)* | If set, imported assets are ALSO added to this one fixed album (created on demand) |
| `INCLUDE_EXTENSIONS` | *(empty)* | Comma-separated extension allow-list; empty = ask Immich |
| `STATE_DB` | `/data/state.db` | SQLite state DB path |
| `BIND_HOST` / `BIND_PORT` | `0.0.0.0` / `8099` | Hook/status HTTP listener |
| `DEVICE_ID` | `copyparty-immich-bridge` | `deviceId` reported to Immich |
| `IMMICH_VERIFY_TLS` | `true` | Set `false` for self-signed Immich certs |
| `WORKERS` | `1` | Parallel import workers (1 is right for most setups) |
| `LOG_LEVEL` | `INFO` | `DEBUG` for per-request detail |
| `BRIDGE_TOKEN` | *(empty)* | Secret for the web page / `/api/*` and for `/hook`. **Empty = the settings API is switched off** and `/hook` stays open (old behaviour). The installer generates one |
| `BROWSE_ROOTS` | *(empty)* | Folders the web page's folder picker may list, and watched folders must sit inside (the installer sets it to copyparty's data mount). Empty = no folder picker |
| `SETTINGS_FILE` | `/data/settings.json` | Where settings saved from the web page are kept (on the state volume) |
| `USERS_FILE` | `/data/users.json` | The other people (Immich key, folders, copyparty logins), written by the People tab. Holds API keys: mode 600. Unreadable = the bridge refuses to start |
| `PEOPLE_ROOT` | *(empty)* | Folder-per-person mode: a folder whose subfolders are named `<firstname>-<immich user id>`. The main account then imports only its own folder; a folder nobody is set up for is imported by nobody (also editable on the page: People tab) |
| `IMMICH_ML_URL` | *(empty)* | Immich's machine-learning service (e.g. `http://immich_machine_learning:3003`), used by Fix locations to join look-alike groups. The installer finds it and attaches the bridge to its Docker network (`IMMICH_ML=<container>` picks one, `IMMICH_ML=off` disables). Empty = groups by time only |
| `IMMICH_CLIP_MODEL` | `ViT-B-32__openai` | The image-recognition model asked for; set it to the one in Immich's Administration > Machine Learning, or the service loads a second model |
| `GEOFIX_LOOK_ALIKE` | `0.80` | How alike (CLIP cosine similarity, 0-1) two groups' frames must be to be joined |
| `GEOFIX_SHOT_INTERVAL_S` | `90` | Seconds a shot assumed when dating an undated file from its file number and only one dated neighbour |
| `AUTO_FIX` | `false` | After import, set place and local time from the account's own geotagged photos, on strong evidence only (also editable through `PUT /api/config` as `auto_fix`). Main account only |
| `AUTO_FIX_SAME_MOMENT` / `AUTO_FIX_LOOKS_LIKE` | `0.85` / `0.75` | Image similarity (Immich's CLIP model) for two shots of the same moment (sets a camera's clock), and for the same scene (gives the place of an outing). Needs `IMMICH_ML_URL` |
| `STACK_RAW` | `true` | Stack each camera RAW (dng nef nrw orf arw cr2 cr3 rw2 raf raw pef srw) behind the JPG/HEIC with the same name in the same Immich folder, the JPG as the cover. The first sweep covers the whole library, later ones what Immich received since (every 10 min). Pairs already in a stack are left alone; once per pair. Main account only; the key needs `stack.read`, `stack.create` + `asset.update` |
| `AUTO_FIX_WINDOW_S` | `1800` | How far in time a geotagged photo may be from a file to count as evidence |
| `LINK_RECHECK_HOURS` | `6` | How often every imported shared link is read again for files added since (at least 0.5; `0`/`off` = never). Watching a link ends only when the link itself says nothing is shared on 3 checks in a row over at least a day; network problems never end it. |
| `LINK_KEEP_DAYS` | `7` | Days a file saved from a shared link stays on the NAS when automatic correction has not finished with it; once it is in Immich and corrected it is deleted at once. |
| `XMP_WAIT_S` | `45` | Seconds a RAW photo (or a photo in a folder with XMP files) waits for its camera sidecar to arrive before it is imported; 0 = never wait. The sidecar goes to Immich with the photo. |
| `AUTO_FIX_TIME_TAG` | `Bridge/Date-time fixed` | Immich tag put on every picture whose date or time the bridge corrected (`Parent/Child` nests it; the key needs `tag.create` and `tag.asset`). Empty = no tag. |
| `AUTO_FIX_NOTE_BATCH` | `20` | Corrections made before 0.15.0 that get their note and tag per pass (after the new work); 0 = leave them as they are. |
| `AUTO_FIX_PAUSE_S` | `6` | Seconds to wait after each automatic change (at most 50 every 5 minutes), so Immich never gets a burst. |
| `BACKOFF_LOAD` / `BACKOFF_LOAD_OK` | `3.0` / `1.5` | Load per CPU at which the bridge backs off, and under which it resumes |
| `BACKOFF_PING_S` | `5` | An Immich ping slower than this counts as overloaded |
| `MQTT_URL` | *(empty)* | `mqtt://[user:pass@]host:1883`: publish state and events under `ImmichBridge/` (also `mqtt_url` on `PUT /api/config`). Empty = off |
| `PUBLIC_URL` | *(empty)* | The address others reach this page at; used in `/llms.txt` and to register in a device index over MQTT |
| `COPYPARTY_URL` | *(empty)* | Switches on **browser upload** (`/upload`): copyparty as the bridge reaches it over Docker, e.g. `http://copyparty:3923` (the installer writes it with `UPLOADS=1`). Empty = off |
| `COPYPARTY_VERIFY_TLS` | `true` | Check copyparty's certificate when `COPYPARTY_URL` is https |
| `TRUSTED_PROXIES` | *(empty)* | Addresses or networks of the HTTPS reverse proxy in front of the bridge (comma or space separated). Only from these is `X-Forwarded-For` believed; the bridge passes the real client address on to copyparty, so copyparty's bans land on the client, not on the bridge |
| `SOURCE_MAPS` | *(empty)* | Several copyparty containers: `name\|/their/path=/bridge/path[,…]` — how to translate hook paths from the container whose hook sets `IMMICH_BRIDGE_SOURCE=name` (the installer writes this for `EXTRA_COPYPARTY`) |

## Web page (settings, folder picker, status, logs)

Open `http://<vm>:8099/` (the installer prints a link with the token in it). Everything below
is behind `BRIDGE_TOKEN`:

- **Status** — counts, queue, recent files with errors.
- **Folders & settings** — add/remove several watched folders with a folder picker, star the
  ones imported first, scan interval, file-age guard, retry budget, post-import action, folder-named albums, one fixed album,
  allowed file types, log detail. Changes apply **immediately, no restart**, are validated
  first (nothing is applied if any field is wrong) and are saved on the state volume.
  Saved values win over the compose/env values until you press **Reset to installer defaults**.
- **Logs** — live tail with level + text filter and a **Download log** button (last 2000 lines
  since the container started; `docker logs immich-bridge` for older history).
- **Scan now** — runs the sweep immediately.
- **Pause imports / Resume imports** (header button) — stops anything new being imported while you check
  what it has done. The file being imported at that moment finishes; new uploads are still noticed and queued
  (the Status tab shows how many are waiting) and import as soon as you resume. The pause is saved, so a
  restart does not silently resume. Copyparty uploads and the rest of Immich are unaffected.

What the page deliberately cannot change (needs a compose change or restart): the Immich
URL and API key, the port, the worker count, and which host folders are mounted. A container
cannot see the host filesystem beyond what is mounted into it, so the folder picker lists
only what is mounted (the installer mounts copyparty's whole data root). To add a folder from
somewhere else, add a volume mount and re-run the installer. To change the port re-run the
installer with `BRIDGE_PORT=9000`. `move`/`delete` after import also need the data mounted
read-write (installer option `WRITABLE=1`); the page refuses them while it is read-only.

**Add photos from a shared link** (Status tab): paste a Google Photos shared album or Google Drive folder link, pick
one of the suggested album names (or type one) and press Import. The originals are saved to a new folder inside the
person's upload folder, imported into an album of that name, corrected like any upload, and the NAS copy is deleted
once Immich has the same bytes and correction has finished (or after `LINK_KEEP_DAYS`, default 7). Needs
`WRITABLE=1`.

When you paste, the card says how many items came in through the same link before (they are skipped, not downloaded
again) and how many look like photos you already have (same second or file name: an estimate; Immich itself keeps one
copy of anything byte-identical). Each import then shows where its files are, refreshed live:
`274 at the link · 274 downloaded · 251 in Immich · 23 uploading (Immich busy, waiting) · 120 corrected (or already right) · 101 waiting for correction · 274 on the NAS`,
plus files Immich would not take (with the reason) and files the corrections looked at but could not settle yet.

Every imported link stays **watched**: every `LINK_RECHECK_HOURS` (default 6) the bridge reads it again, downloads
what was added since into the same folder (so the same Immich album) and tries again what failed. Files removed from
the link stay in Immich and are only counted. Each import shows its watch line, e.g.
`Watching the link for new files · checked 30 min ago · next check in 5 h · 1 added to the link later and imported`,
or why it is not: `last check could not reach it (...)` (a network problem; never ends the watching),
`The link says nothing is shared (2 checks in a row, for 6 h)`, `Not watching the link: the link stopped working (HTTP 404)`.
`Check now` reads it at once, `Stop watching` / `Watch again` switch it per import. Checks wait while imports are
paused or Immich is overloaded. MQTT: `ImmichBridge/state/links` (counts only, no album names) and an event when new
files are found or a link stops working.

## Browser upload (`/upload`)

Upload from any browser on the home network or VPN, without the phone app: a desktop or a phone opens
`https://<the bridge's https name>/upload`, signs in with **their own Immich account**, and uploads into **their own
copyparty folder**; the bridge then imports it as usual. Switch it on with `UPLOADS=1` when installing (sets
`COPYPARTY_URL`), and see INSTALL.md "Browser upload" for copyparty's side.

- **Pick or drop**: Files…, Folder…, or drag files and folders onto the page. Desktop Chrome/Edge also offer
  *Folder (allow deleting)…*.
- **Same plan as the app**: files are grouped like the app does (Insta360 lenses and previews, DJI/OSV side files,
  XMP sidecars) and each group gets the app's folder name `<Place> <YYYY-MM-DD> <Camera>` with alternatives and
  *Type a name…*. The camera comes from EXIF or the Insta360 trailer, the place from photo GPS or the person's own Immich
  photos that day. The page sends the bridge only the bytes it asks for (a photo's header, a few trailer pieces), never
  whole files. Groups already on the server (same name and size, not partial) start unticked.
- **Upload**: up2k through the bridge (`/api/upload/handshake`, `/api/upload/chunk`), with the person's OWN copyparty
  login, paths pinned under their own volume, every chunk streamed and checked against copyparty's chunk ids. A file
  copyparty already has needs nothing and gets no confirm (no duplicate names). Parallel connections, smallest first,
  pause / resume / stop / skip / retry.
- **Errors and resume**: the app's network rules (wait 5 s, 10 s, 30 s, then every minute; quick checks when the
  network comes back; give up after 30 min; stall watch 15 s / 45 s; 3 recoveries without progress = needs attention).
  After a reload, pick the same files again: only the missing chunks are sent.
- **Into Immich**: each file's line goes *on copyparty (verified)* → *seen by the bridge* → *in Immich* → *corrected*.
- **Deleting originals**: desktop Chrome/Edge, folder picked with *allow deleting*, switch on for that upload: an
  original is deleted only when copyparty confirmed it, the bridge holds its receipt, the page re-read the original and
  every chunk id matched the upload (the bridge checks that too), the file did not change since, and the bridge reports
  it in Immich (or Immich does not take that type). Anything else keeps the original and says why. *Keep original*
  per file. Other browsers (Android Chrome, iPhone Safari) cannot delete files: they get a **safe to delete** list to
  copy or download.
- **Copyparty's bans** (a day for an address after a few wrong passwords or refusals): the bridge stops a person at the
  first refused login and never retries it, allows 3 wrong copyparty passwords an hour, pauses after 5 refusals in 2
  minutes, and passes each client's own address so one person's mistakes don't block everyone.
- **Limits**: works only on the **https** address (browsers compute the file checks only in a secure page); a page can't
  reopen files after the tab is closed; phones pause uploads when the screen locks or you switch apps (the page keeps
  the screen on while uploading). Accounts that sign in to Immich through another service (OAuth) have no password to
  sign in here.

The admin can upload for anyone: the bridge page's **Upload** button opens `/upload?user=<person>` with the bridge
token (that person's copyparty login is still needed, unless the bridge names people to copyparty, below).

**Behind a household sign-in.** Two independent switches replace the two passwords:

- `house_signin` (env `HOUSE_SIGNIN`): `/upload` believes the `Remote-Email` header of the sign-in proxy (only from
  `TRUSTED_PROXIES`) and matches it to a person through `house_api_url`, so nobody types an Immich password. The proxy
  **must remove** any `Remote-*` header a visitor sends, on every path including those it lets through unsigned.
- `COPYPARTY_IDENTITY_KEY` (installer): the bridge tells copyparty who each person is (`idp-h-usr: X-Bridge-User`) and
  proves it with a secret header (`idp-h-key`, its name kept in that root-only file). No copyparty password is typed or
  stored, and copyparty still applies each person's own rights. The name is the person's volume: the folder
  `<name>-<their Immich id>` is volume and copyparty user `<name>`; it never comes from the page.

### Install as an app

On the https address, the bridge installs as a web app: Chrome on Android offers *Install app* (or menu → *Add to Home
screen*), desktop Chrome/Edge show an install icon in the address bar. It opens in its own window with its own icon,
starting on the bridge page; long-press the icon for *Upload*. With browser upload on, the app also appears in
Android's **share sheet**: select photos or videos in Gallery or Files → Share → *Immich Bridge*, and they open on the
upload page ready to plan (sign in first if asked). The app is the same page: uploads still pause when the phone is
locked or you switch apps. A small service worker (`/sw.js`) handles only the share; nothing is cached.

## Fix locations (missing GPS / time zone)

GoPro and Insta360 files often carry a clock time with no time zone and no GPS. The **Fix locations** tab
(`/?t=locations`) scans a folder for such files, suggests a place and time zone for each group from your own Immich
photos taken around the same time, and lets you confirm. Accepted choices are sent with each file as an XMP sidecar
when the bridge imports it. Files are never modified and nothing is written next to them. See `CHANGELOG.md` (0.3.0)
for the limits. Example of what is sent next to `GX010011.MP4` (made-up data):

```xml
<exif:DateTimeOriginal>2026-06-14T10:20:05+01:00</exif:DateTimeOriginal>
<exif:GPSLatitude>41,9.096000N</exif:GPSLatitude>
<exif:GPSLongitude>8,36.654000W</exif:GPSLongitude>
```

How files are grouped and dated (0.5.0):

- **Groups follow real recording time.** A new group starts after a 3-hour gap from where the previous *recording*
  ended. GoPro chapters (`GH01nnnn`, `GH02nnnn`, …) are one recording; its end comes from the chapters' close times,
  so a time-lapse that plays for 5 minutes but took 80 minutes ends 80 minutes later.
- **Look-alike groups are one card.** Groups of one folder within 12 hours of each other whose frames look like the
  same place are joined, using Immich's own image recognition (its machine-learning container, `IMMICH_ML_URL`; only
  small preview frames are sent to it). **Split into separate cards** keeps them apart (remembered) as linked cards
  with **Use for both**; **Join again** undoes it. Without the service, groups are split by time only.
- **An unset camera clock is no date.** Jan 1 00:00:00 of any year, a Jan 1–2 date followed by a shot from the same
  camera 300+ days later, a date before the camera model existed, or a future date. Such files (and files with no
  date) are dated from the camera's own file number (`DSC_0042`): between two dated shots of the same camera and
  folder, else about 90 s a shot (`GEOFIX_SHOT_INTERVAL_S`) from the nearest, at most 40 shots away. The estimate goes
  to Immich with a description saying how it was made (`Date estimated by copyparty-immich-bridge: …`).
- **A geotagged shot next to an untagged one** (same camera and folder, at most 10 file numbers away) is the first
  suggestion for its place.

**Nightly review.** At 01:00 US Pacific the bridge counts the last day's trouble by kind (failed imports, files
still waiting for a time zone or place, shared links it could not read, its own warnings; the browser-upload part
adds its own) and keeps a list in `/data/routines.db`: open (no code recovers from it yet), built (a tested routine
does; seen again, it is opened again) or skip (not worth a routine, with the reason). It calls no language model,
changes nothing in Immich or on the NAS, and publishes only the counts on `<root>/routines`. To read or decide:
`docker exec immich-bridge python -m bridge.routines list` and `... mark <kind> built|skip|open "<reason>"`.

**Automatic correction (`AUTO_FIX`).** When the queue is empty, files the bridge imported without a place are checked
against the account's geotagged photos. A change needs a known true instant and agreeing photos within 30 minutes (two
within 5 km of each other, or one within 10 minutes). Everything else is left alone and listed with its reason at
`GET /api/geofix/auto`; `POST /api/geofix/auto/run` starts a pass now. Each change is logged with the values it replaced.

It also corrects wrong camera clocks:

- **Proven by the file**: a GoPro HERO11 or later stores its zone and keeps its clock in UTC, an Insta360 name holds the
  wall clock next to a UTC tag. When Immich shows a different instant, or the right instant in the wrong zone, the time is
  corrected even without a place. A clip exported without the zone tag follows the clips numbered within 5 of it.
- **A DJI name next to its tag**: `CAM_20260610144013_0001_D.MP4` holds the camera's wall clock; when the tag in the
  file is a real zone's distance away, the tag is the true instant in UTC (Osmo 360). Equal name and tag prove nothing.
- **A camera left on another zone** (photos with no zone, Insta360 names): the second the camera wrote the file gives
  the zone its clock was on; it counts only when a video of the same camera, nearest in time before or after, proves
  that same zone. The setting may change during the day: a morning photo taken before the camera was set right follows
  the morning's videos. A copied file (new modified time) or a video that disagrees proves nothing.
- **The note and the tag**: every time correction adds the line `bridge: date/time fixed from <what Immich showed> to
  <the corrected time>` as the last line of the picture's description in Immich (below anything already there; a later
  correction updates that line and keeps the first time), and the tag `AUTO_FIX_TIME_TAG`. File names and the files
  themselves are not changed. The description it replaced is in the `changes` table.
- **Found from pictures**: for a camera with no zone (most compact and DSLR cameras), pictures of that camera in a
  folder are compared with pictures from devices whose clock is trusted (your phone, clips corrected above) using the
  image model of Immich's own machine-learning service. Shots of the SAME MOMENT (similarity of at least
  `AUTO_FIX_SAME_MOMENT`) give the camera's clock offset; at least 3 pairs must agree within 3 minutes, otherwise nothing
  changes. Example: a camera left on another zone and 12 minutes adrift is found to be "8 h 11 min behind UTC" from
  13 shots that match a GoPro's. Each trusted picture counts for one moment only (the camera shot most like it), so a
  scene that looks the same all afternoon cannot pass for many moments.
- **A camera set by hand is not proof**: a DSLR, mirrorless or compact camera (Canon, Nikon, Sony Alpha, Fujifilm,
  Olympus/OM, Panasonic, Pentax/Ricoh, Leica, Sigma, Hasselblad, Kodak) has its clock AND time zone set by hand, while a
  phone sets both from the network. So the zone such a camera writes is not trusted: its clock is found from phone
  pictures of the same moment as above, and only when no phone or other trusted picture exists within 15 hours is
  the camera's own zone used. These cameras are never the reference for another camera's clock.
- **The place of an outing**: when no geotagged photo is within 30 minutes, your geotagged photos from 3 hours before to
  3 hours after that camera's outing that look like it (`AUTO_FIX_LOOKS_LIKE`) give the place, only if they all agree on one spot.

![Fix locations tab](docs/ui-fix-locations.png)

## Endpoints

- `POST /hook` — copyparty event receiver (single JSON object, or a list for
  `xiu` batch hooks). Needs the token when `BRIDGE_TOKEN` is set
- `GET /status` — open: totals only (counters by status, queue depth, `paused`, backlog, `users`, `backoff`); the per-person keys (`watch_dirs`, `priority_dirs`, `albums`, `recent`, `active`) are present but empty. With the bridge token (`X-Bridge-Token`) it adds watch/priority dirs, album health (`albums`: key permission check, added/failed counts, last error, back-fill progress), the 20 most recent items and `extras` (auto-correct counts, MQTT); `?user=<id>` (token) is one person's view
- `GET /status/me` — the phone app's own view: header `X-Immich-Token: <the app's Immich access token>`. The bridge asks Immich (`/api/users/me`) whose token it is and answers that person's `?user=` view plus `me` and `immich_user`. 401 = no or wrong token, 404 = an Immich user with no bridge account, 503 = Immich could not be asked (try later). Answers are remembered 5 min (60 s for a wrong token), keyed by a hash; the token is never logged. Send it over https only
- `POST /api/links/inspect` `{"url"}` — reads a shared album: title, photo/video counts, days, `suggestions` (first = default); `POST /api/links/import` `{"url", "name"?}` — starts the download + import (202 with the job); `GET /api/links` — recent jobs with `kept_on_nas` and `stages` (downloaded, on_nas, uploading, in_immich, not_taken, corrected, checked, waiting), plus `backoff`; inspect also returns `imported_before` and `look_alikes`. Bridge token (`user` = person), or `X-Immich-Token` (always the signed-in person)
- Browser upload (when `COPYPARTY_URL` is set): `GET /upload` (page), `POST|DELETE /api/session` (Immich sign-in),
  `GET /api/upload/me`, `POST|DELETE /api/upload/login` (the person's copyparty password, write-only), `PUT /api/upload/settings`,
  `POST /api/upload/plan` (rounds: byte ranges asked, then `{v:1, groups}`), `GET /api/upload/ls?folder=`,
  `POST /api/upload/handshake`, `POST /api/upload/chunk`, `POST /api/upload/status`, `GET|POST /api/upload/receipts`.
  Header `X-Immich-Token` (the signed-in person only), or the bridge token with `user`
- `GET /manifest.webmanifest`, `GET /sw.js`, `GET /icons/*` — the installable web app (open; the manifest's share
  target and Upload shortcut only when browser upload is on). `POST /upload/share` — Android share target (the
  service worker catches it; without one the bridge answers 303 to `/upload?share=lost`)
- `GET /healthz` — liveness (open)
- `GET /` — the web page (the page itself is public; all data behind it needs the token)
- `GET|PUT /api/config`, `POST /api/config/reset`, `GET /api/fs?path=`, `GET /api/logs`,
  `GET /api/logs/download`, `POST /api/scan`,
  `GET|POST /api/users`, `PUT|DELETE /api/users/<id>`, `POST /api/users/check`, `GET|POST /api/users/<id>/adopt`, `GET /api/people-folders` (dropdown data), `POST /api/users {people_folder, api_key}` (folder-per-person add), `POST /api/users/ignored/remove` (the People tab; see INSTALL.md "More than one person"; `?user=<id>` or `{"user": id}` scopes the other endpoints, default `main`), `POST /api/pause` (`{"paused": true|false}`), `POST /api/reimport` (`{"confirm": true}`: forget what was imported and import it all again), `POST /api/account/ack` (accept the current Immich account), `POST /api/albums/backfill` (add everything already imported to its folder album), `POST /api/albums/recheck` (re-test the key's album permissions) — the web page's backend. Send the token as
  `X-Bridge-Token: <token>` or `Authorization: Bearer <token>`

## Notes & limits

- **Safety**: files are only moved/deleted *after* Immich has confirmed the
  content (fresh upload or checksum duplicate). Default is to touch nothing.
- Sidecar files (`.xmp`) are not imported standalone (Immich doesn't accept
  them without their asset); they're recorded as skipped.
- The state DB is authoritative for "already imported" — deleting an asset in
  Immich will not cause a re-import unless you also clear the DB row (or the
  file's mtime changes). This is deliberate: it makes deleting from Immich safe.
- The bridge never writes to copyparty's `.hist` or interferes with up2k;
  it only ever reads completed files (and moves/deletes them if you opt in).

## Development

```
python3 -m pytest tests/          # unit + stub-server integration tests
```
