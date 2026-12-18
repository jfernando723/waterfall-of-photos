# Waterfall of Photos

## Read this before anything else

**This is a personal project, and the code is AI slop.**

Every line here was written by an AI. I am not a programmer, and I am too ignorant of
programming to find the errors in AI slop code. Nobody who could find them has looked.

| | |
|---|---|
| **Should you use it?** | **No. I do not recommend that anyone use this code.** |
| **If you use it anyway** | It is entirely at your own risk. It handles your photos and removes files on purpose (see "Copy, never move" below). Nothing here is promised to work, to be safe, or to keep anything. |
| **Updates** | Unlikely. Assume this is the last version there will ever be. The software it is built on will go out of date and nobody will repair it. |
| **Support** | None. Zero. Issues and pull requests will most likely never be read. |
| **Has it run on a real NAS?** | **Yes, on the one machine it is built for.** It starts, uses the video chip, shows its wall, takes uploads from its own page, takes copies from the NAS's own file manager (since 0.6.1; every version before refused them) and converts what it is given. That is one machine, for a few days. Nothing below has been seen anywhere else. |

It is public for one reason: so that my own NAS can download it without my carrying a
file to it. That is all.

## What it is

Waterfall is a private scrolling wall for your own photos and videos. It was made for
one household: the pictures live on a NAS at home, and are looked at from a phone a
long way off, over a slow link (about 275 ms away, 1 to 2.6 MB per second).

**It is built for one machine, and every setting in it is that machine's:**

| | |
|---|---|
| Machine | Synology DS920+ |
| Processor | Intel Celeron J4125, 4 cores, 2 GHz, with an Intel video chip |
| Memory | 8 GB |
| System | DSM 7.4.1, with Container Manager |

No other machine has been considered.

| | |
|---|---|
| Opening it | The address shows the **Visible** wall at once. No sign-in, no username. |
| Its icon | In a browser's tabs and new-tab page, and on a phone's or tablet's home screen: in Safari on an iPhone or iPad, **Share → Add to Home Screen** gives a Waterfall icon that opens the wall full screen. Drawn by `scripts/make-icons.py`. |
| Admin | The **···** menu asks for the admin password. That opens the admin menu: the library status, adding pictures, and the switch to the **Hidden** wall. Signing in does not change the wall; the Hidden one is shown only when that switch is used, behind the menu, which stays open until you close it. Left untouched for half an hour, the page signs the admin out by itself and goes back to the Visible wall. **Leaving the page puts the Visible wall back** (another app, the home screen, a locked phone, another tab, or closing it), so whoever opens it next sees that one; while the admin is still signed in, the switch brings the Hidden wall back exactly where it was. |
| The wall | Every photo and video as a grid that never ends. Shuffle, Newest or Oldest; All, Photos or Videos. Video tiles play a few silent seconds. |
| Sections | Each folder is a section; a folder inside a folder is a sub-section. |
| Tags | The admin can tag an item so that it also appears in another section, without a second copy of the file. |
| The viewer | One item per screen, one swipe per item. Pinch to zoom a photo. Videos choose their own quality from five sizes, 360p to 1440p, to suit the link. Videos start silent; once the sound button is tapped on, every video after has its sound, past any photos and under the auto-scroll, until it is tapped off. |
| Albums by town | A photo's details name the town it was taken in, worked out on the machine itself from its GPS position, with no map service asked. Tap the town to see every photo and video taken there, from any folder and any year. |
| The map | Only with a map server of your own (see "The map", below). A button beside the ··· menu opens a map of where the photos on the wall were taken: each a small thumbnail, and photos close together one stack showing the newest of them. Tap a stack and the map zooms in until it comes apart; tap a single photo, or a stack all taken on one spot, and it opens in the viewer, and Back returns to the map. It shows exactly what the wall shows (its section, tag or town, Photos or Videos), and the Hidden wall's map only to the admin. A photo's details have **Show on map**. Everything the map needs comes through Waterfall's own address: the phone asks no other site, and the map server learns nothing about the photos. |
| Details | When it was taken, the nearest town and country, the camera, and the copies that exist. |
| Removing | Not from the page: it shows and never deletes, so that it can be put in a child's hands. The admin removes things where they were copied in, through the import door. |
| Hidden | Decided by the folder and by nothing else. There are two roots, `Visible` and `Hidden`. What is copied into `Hidden` needs the admin password from the moment it arrives. |
| Adding pictures | Two ways, both needing the admin password. From the admin page: pick a wall and a folder, choose photos and videos on a phone or a computer, and they are uploaded, several hundred at a go if you like. It shows how far it has got, how fast and how long is left; it waits out a dropped connection and carries on. Or from the NAS itself: its file manager copies folders in through the import door. |
| Live Photos | A still and its short clip, copied in together under the same name, become one item: the photo, with a LIVE button. Hold a finger on the photo, or tap LIVE, and the clip plays over it. |
| Key photo | The admin, and only the admin, can show a Live Photo by any moment of its clip instead of its still, on the Visible and the Hidden wall alike, both on its tile and in the viewer, as Photos on an iPhone does it (**Make Key Photo**): (i) → **Change the key photo**, then a slider, one step per frame. **Original** puts the still back exactly as it was; its own copies are never touched. Anyone else sees the picture chosen and nothing else of it, and the server refuses them. |
| Auto-scroll | The admin, and only the admin, can set the viewer moving on by itself: ··· → admin → **Auto-scroll**, the minutes on each item, whether to wait for each item's best copy (the next video, past any photos, is then fetched whole into the phone's memory before it is shown, at the largest size that arrives in time and up to 150 MB, while nothing else fetches video), and a slow pan and zoom on photos, then **Start auto-scroll**; the same controls are at the very top of an item's (i) in the viewer, and start from that item. A video shorter than the time plays again until the time is up, and the play under way then is finished; a longer one plays once. **■ Auto** at the bottom stops it. Nobody else sees any sign of it: not in the menu, not in the viewer, and nothing is stored on their device. Its own moves do not keep the admin signed in: after the half hour it carries on on the Visible wall, with its button gone (Back stops it), and stops on the Hidden one. |

Full-size files are never sent to the phone. Each one is converted once, in advance,
into small copies: three sizes of WebP for a photo; five sizes of H.264 and a short
silent preview for a video.

| The wall | One item | Sections | Admin |
|---|---|---|---|
| ![The wall](docs/screenshots/wall.png) | ![One item](docs/screenshots/viewer.png) | ![Sections](docs/screenshots/sections.png) | ![Admin](docs/screenshots/admin.png) |

The pictures in these screenshots are coloured rectangles made by the test suite. No
real photo is in this repository, and none ever should be.

## Copy, never move

**Waterfall keeps small copies only.** Once a file is converted and its copies are
checked, Waterfall **removes the full-size file** it was given and leaves a small text
file in its place. The one exception is a Live Photo's own clip: a few megabytes, kept
beside its copies and never sent to anyone, so that its key photo can be cut from the
clip as the camera recorded it.

If you **move** your photos into it, the copy it removes was the only one, and what
is left is a smaller, lower-quality version. **Only ever copy files in, and keep your
originals somewhere else.** Setting `WATERFALL_KEEP_ORIGINALS: "1"` makes it keep the
full-size files as well, at the cost of the disk space.

## Security, bluntly

Read `SECURITY.md`. The short version:

- **Do not expose this to the internet.** It speaks plain http. Passwords and pictures
  cross the network unencrypted.
- **The Visible wall is open to anyone who can reach the port**, including each
  picture's date, camera and exact GPS position.
- **Whoever opens a fresh install first chooses the admin password.**
- **It runs whatever you copy in through ffmpeg, ExifTool and Pillow.** A file made to
  attack one of those is a real risk, and the ready-made image will not be kept patched.
- **"Hidden" means "needs the password", not "encrypted".**

## If you run it anyway

There is an image, because my own NAS uses it: `ghcr.io/jfernando723/waterfall-of-photos`.
Each version was built once, when it was published, and **is not rebuilt as the software
inside it goes out of date.** If you want a current one, build it yourself (below).

The compose text is set for the machine above: it lets the container use up to 4 GB,
because converting a 4K HDR phone video without the video chip takes about 2.6 GB for the
converter alone (measured), and it passes in that machine's Intel video chip.

**With the ready-made image.** Take `docker-compose.yml` from this repository and start it.
On a Synology NAS that is Container Manager → Project → Create → "Create
docker-compose.yml", paste the file's text, and finish; the NAS downloads the image by
itself. Anywhere else:

```
docker compose up -d
```

**Building it yourself.** This also runs the whole test suite; if a test fails, no image
is made.

```
git clone https://github.com/jfernando723/waterfall-of-photos.git
cd waterfall-of-photos
docker build -t ghcr.io/jfernando723/waterfall-of-photos:0.9.0 .
docker compose up -d
```

| Step | What you do | How you know it worked |
|---|---|---|
| 1 | Start it, either way above | `docker ps` (or the NAS's container screen) shows `waterfall` as `healthy` within a minute |
| 2 | Open `http://<the machine's address>:7275` straight away and choose the admin password | The page changes from the set-up form to an empty wall |
| 3 | **From a phone or a computer:** the ··· menu → admin → **Choose photos and videos**. Pick the wall and a section first | A bar fills as they are sent; the admin page then shows them counted as waiting, then converted |
| 4 | **Or from the machine itself:** connect a WebDAV client to `127.0.0.1`, port `7276`, any username, the admin password. On a Synology NAS: File Station → Tools → Remote Connection → Connection Setup → WebDAV | You see two folders, `Visible` and `Hidden` |
| 5 | **Copy** folders of photos and videos into one of them | The admin page shows them counted as waiting, then converted |

If the container will not start and the error mentions `/dev/dri`, the video chip could
not be passed in: delete the two `devices:` lines from `docker-compose.yml`. It then
converts in software and says so on its admin page.

If a file manager will not copy something in through the import door, the container's log
says what the door refused and why (on a Synology NAS: Container Manager → Container →
`waterfall` → Log). Setting `WATERFALL_DAV_LOG: "1"` makes it write down every request.
It never writes a file or folder name. From 0.6.2 the door never waits for its log: lines
that cannot be written are dropped and counted.

**After a power cut, or a copy that stopped part-way, copy the same folders in again, to
the same place, choosing Overwrite.** A file is recognised by its content: what is already
converted is not converted again and does not appear twice, and what was missing or damaged
is made. Then press **Look for new files now** on the admin page. From 0.6.2 that also
checks the small copies of everything finished, and the page says what it found
(**Checked**), what failed and why (**Failed**), and what is in the folders without being
an item (**Left alone**).

**From an iPhone**, the page can only be given what Safari hands it: a Live Photo chosen
from the photo library arrives as a still without its clip, and the phone may shrink a
video before sending it. A Live Photo keeps its clip when the still and the clip are
copied in as two files with the same name, which is how a computer or a NAS stores them.

**To send Live Photos from an iPhone with their clips** (tried on iOS 26): in Photos, select
them, tap Share, scroll to the very bottom of the list and choose **Export Unmodified
Original**, and save into a folder in Files. Each Live Photo is two files there,
`IMG_1234.HEIC` and `IMG_1234.MOV`, the originals byte for byte. Then on the admin page tap
**Choose photos and videos → Choose Files** (not Photo Library), open that folder and choose
everything in it. Send each still with its clip, in the same go: the page sends stills first,
so every clip finds its still, but a clip that arrives on its own before its still becomes a
short video of its own. Edits made in Photos are not exported. AirDrop to a Mac, with
**Options → All Photos Data** turned on, also gives the two files.

### Settings

All of them go under `environment:` in `docker-compose.yml`. None is required.

| Setting | Default | What it does |
|---|---|---|
| `TZ` | `Etc/UTC` | Your time zone. Only matters for files that carry none of their own. |
| `WATERFALL_ADMIN_PASSWORD` | not set | Sets the admin password on the very first start, so nobody else can reach the set-up page first. Ignored afterwards. |
| `WATERFALL_VIEWER_PASSWORD` | not set | With the one above: also asks for a password before showing the Visible wall. |
| `WATERFALL_KEEP_ORIGINALS` | `0` | `1` keeps the full-size files as well as the small copies. |
| `WATERFALL_ADMIN_IDLE_MINUTES` | `30` | How long the admin stays signed in without touching the page. |
| `WATERFALL_HWACCEL` | `auto` | `off` never tries the video chip. |
| `WATERFALL_VAAPI_DEVICE` | `/dev/dri/renderD128` | Which device the video chip is. |
| `WATERFALL_TRUSTED_PROXY` | not set | The address of a reverse proxy in front of Waterfall, if you have put one there to add https. |
| `WATERFALL_PLACES` | `/data/places-preferred.tsv` | A file of your own place names (format in `waterfall/data/places-preferred.tsv`). |
| `WATERFALL_DAV_LOG` | `0` | The import door always writes a line to the container's log for a request it refuses. `1` makes it write one for every request: what was asked and what was answered, never a file or folder name. For finding out why a file manager will not copy something in. |
| `WATERFALL_PORT`, `WATERFALL_DAV_PORT` | `7275`, `7276` | The ports inside the container. To change the ports on your machine, change the left-hand numbers under `ports:` instead. |
| `WATERFALL_MAP` | not set | The address of your map server (next section), for example `http://192.168.1.20:8100`. Not set: no map, and no map button. |

### The map

Waterfall draws a map only from a map server of your own, and never fetches anything from a
map company. Given `WATERFALL_MAP`, it relays these addresses of that server at `/map/`, and
nothing else: only reading, behind the same password as the wall, with none of the visitor's
cookies or details passed on.

| Address | What it must answer |
|---|---|
| `styles/dark.json` (and `styles/light.json`) | A MapLibre style; Protomaps' "dark" basemap works as it is. Its `sources`, `glyphs` and `sprite` addresses must be built from the `X-Forwarded-Proto`, `X-Forwarded-Host` and `X-Forwarded-Prefix` headers Waterfall sends, so that they lead back through Waterfall |
| `tiles/osm.json`, `tiles/osm/{z}/{x}/{y}.mvt` | Its TileJSON (a `?v=` of digits is passed on) and vector tiles |
| `fonts/{fontstack}/{range}.pbf`, `sprites/{dark,light}[@2x].{json,png}` | The style's lettering and symbols |

The admin menu's Library list says whether the map server answers. Where each photo was
taken is read from its own GPS when it is converted, and kept on your machine. The page that
draws the map, MapLibre GL JS, is one of Waterfall's own files, loaded the first time the map
opens. OpenStreetMap's data is credited on the map, as its licence requires.

Build options (`docker build --build-arg NAME=value`), for the user and group the
application runs as and which Intel drivers are included, are described at the top of
the `Dockerfile`.

## What is known not to work, or not known to work

| | |
|---|---|
| The machine it is built for | Installed there once, an earlier version. It started and showed its wall. Nothing has been converted there, so its speed is not known. |
| Copying in from File Station | **Refused on that machine by every version up to 0.6.0**, for every file, with a message about privileges, although File Station connected, listed the folders and made a new one. The log of 0.6.0 showed why: File Station browses with one program and uploads with another, and the uploader asks permission before sending a file (`Expect: 100-continue`) and gives no password until asked. The door said "go ahead" before looking for the password, then refused part-way, and the uploader cannot send a file twice. Since 0.6.1 the door looks for the password first, and File Station copies in. |
| Uploading from the page | Works on that machine, from a computer and, on 0.6.0, from an iPhone. On 0.6.1 and 0.6.2 Safari stalls, on an iPhone and on a Mac (next row); 0.6.3 cures it on an iPhone against a test copy, and has not yet been tried on that machine. From an iPhone a large video over a slow link is only as reliable as the phone staying awake: the page cannot stop it sleeping, though it carries on where it stopped when the page is looked at again. |
| Uploading from Safari | **The cause was found in 0.6.3's making, and 0.6.3 sends the other way.** Versions 0.6.1 and 0.6.2 sent each piece of an upload with `XMLHttpRequest`, the one way a page can show how much of a piece has left. Safari never finishes such a request once it crosses a real network: the server takes the piece and answers, the device receives every byte of the answer, and the request stays open for ever. From an iPhone against a test copy, over a VPN and over the local network, not one piece of 512 KB or more finished (0 of 63), however the server answered; with `fetch`, the way 0.6.0 sent everything, they did. Safari on a Mac never shows it against a copy on the same Mac, because those requests never leave the machine, which is why it took so long to find. 0.6.3 sends every piece with `fetch`, so the percentage moves a piece at a time. Proven from an iPhone against a test copy; **not yet tried against the machine it is built for**, where a Mac's Safari stalled in the same way on 0.6.1 and 0.6.2. Firefox uploads there without trouble. |
| Several File Station copy jobs at once | On that machine, on 0.6.1, they stopped after 178 files and sat there all night. The door's log shows it answered every request it was sent, with nothing refused and no file left half-sent, and went on answering afterwards: File Station stopped sending. One folder at a time has worked since. Why several at once stop is not known. |
| A log that nothing is reading | With `WATERFALL_DAV_LOG` on, it stopped the door for good while the wall went on working. Found on a test machine and closed in 0.6.2; not what happened above. |
| A power cut | From 0.6.2 a full-size file is removed only once its small copies are on the disk, a record of small copies is believed only with the copies, and every finished item is checked when Waterfall starts. Tried against imitations of what a power cut leaves, never against a real one. Up to 0.6.1 a copy damaged that way stayed on the wall as a broken picture, the admin page said all was well, and copying the file in again did not mend it. |
| Live Photos | Work on that machine when the still and its clip are copied in together. A still without its clip is just a photo; nothing in the still says that a clip ever existed. From an iPhone, Export Unmodified Original and then Choose Files carries both (above); tried against a test copy, not yet against that machine. A clip converted on its own before its still arrived stays a separate short video, even if it is sent again. Up to 0.6.2, a clip that was waiting for a still named like `IMG_0006.HEIC_compressed.JPEG` (as some exports name them) was never collected and stayed unseen; fixed in 0.6.3. |
| Key photo | A moment of the clip is about as sharp as the still on a phone's screen and has less detail to zoom into: the clip is recorded at a fraction of the still's size (about 1920 × 1440 against 4032 × 3024 or more), which is as true of Photos on an iPhone. Measured with generated pictures, not a real phone's. A Live Photo converted before 0.7.0 kept only the small copy of its clip, 1080 on its short side and compressed a second time, so a key photo cut from it is softer; copying the still and its clip in again keeps the clip. Tried in Chrome; not yet on an iPhone. |
| Auto-scroll | Tried in Chrome and Firefox on a computer only. A phone locks its screen when nobody touches it; over `https` the page asks the browser to keep it on, but a NAS at home is usually reached over plain `http`, where a page may not, so a tiny blank video plays out of sight while it runs (a playing video keeps a phone's screen on). Whether that still works on current iPhones is not known; if the screen locks, turn Auto-Lock off while it runs. Since 0.8.3 a video the page moves to keeps the sound button's choice on an iPhone too, checked in Safari's engine on a Mac held to the iPhone's rule, not yet on an iPhone. A video fetched whole is played from memory; Chrome and Safari's engine on a computer do that, and a phone that will not falls back to fetching it as it plays. |
| Leaving the Hidden wall | The page puts the Visible wall back the moment it is told it is hidden, which a home-screen page on an iPhone is told when it goes to the background. Tried in Chrome by telling the page so; not yet on an iPhone. What no page can change: a phone keeps its own picture of the screen as it was left, for its list of open apps, so the Hidden wall can show there, and for a moment as the page opens again, until the page draws the Visible one. |
| The Intel video chip | Seen working once: on first start the admin page reported that it decodes and resizes on the chip (VAAPI). At start-up Waterfall converts a test clip through each driver and uses one only if the picture matches the software result; otherwise it converts in software and says so. No real video has been converted with it yet. |
| Speed | Converting 4K phone video in software is slow: on the DS920+, estimated at fourteen to twenty-one times the length of the video. An estimate, not a measurement. |
| Any other machine | Not considered. The memory ceiling, the video chip, the user and group numbers and the install steps are all the DS920+'s. |
| The map | Tried in Chrome on a computer, at a phone's size and a computer's, against one map server on a home network. Safari's engine (on a Mac) loaded it but was never seen drawing it; not tried on a phone. |
| Place names | The list is GeoNames' places of 500 people or more, plus every named village in Sierra Leone and in Chad, plus a short hand-made list of names in Sierra Leone. Those are the places it was made for. Anywhere else, somewhere too small for the list is named for the nearest town on it within 120 km, or not at all. `scripts/make-places.py` rebuilds the list for other countries. |
| Browsers | Made for Safari on an iPhone. On a computer it has been tried in Firefox, Safari and Chrome on one Mac. Until 0.6.2, two fingers on a trackpad in Firefox would not scroll the settings sheet (the wall behind it moved instead) or move the viewer on. On that machine, on 0.6.2, the sheet in Firefox would not scroll right after the admin password was given, until the page was reloaded; that was never reproduced elsewhere, and since 0.6.3 the sheet is opened afresh after the password, as a reload would. |
| Upgrades | No upgrade between versions has ever been tested with a library in it. |
| The ready-made image | Built once and left. Its ffmpeg, ExifTool and everything else in it stay at the versions of that day. |

## How it is put together

Python 3.12 with Flask and waitress, SQLite, plain JavaScript and CSS with no build
step, ffmpeg, ExifTool, Pillow and pillow-heif. One container, one Docker named volume,
no folder from the host. `tests/test_waterfall.py` generates its own stand-in media and
is the best description of what the program is supposed to do.

```
python3 -m venv .venv
.venv/bin/pip install -r requirements-dev.txt
.venv/bin/python -m unittest discover -s tests
bash scripts/dev.sh
```

## Licence and credits

Waterfall's own code is under the MIT licence (`LICENSE`): do what you like with it,
and expect nothing from it.

The image contains other people's software under their own licences, including GPL
programs (ffmpeg, x264, x265). `THIRD-PARTY-NOTICES.md` lists them and says where the
source of each is.

Place names come from [GeoNames](https://www.geonames.org/), licensed
[CC BY 4.0](https://creativecommons.org/licenses/by/4.0/). The map is drawn with
[MapLibre GL JS](https://maplibre.org/) (BSD-3-Clause), included in `waterfall/static/vendor/maplibre/`
with its licence; the map itself, from your own map server, is © OpenStreetMap contributors.
