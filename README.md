<p align="center">
  <img src="src/phobos/web/static/favicon.svg" alt="Phobos logo: a small pink moon" width="120" height="120">
</p>

<h1 align="center">Phobos</h1>

<p align="center">
  <strong>Your photos and videos, organised on your own computer.</strong><br>
  Private, simple, and no cloud: nothing ever leaves your machine.
</p>

---

Phobos is a small app that runs on your computer and opens in your web browser. Point it at
the folders where your pictures are scattered (phone backups, old drives, WhatsApp
downloads...) and it gathers them into one tidy library, sorted by the date each photo
was taken.

Your original files are never moved or changed. Phobos keeps its own organised copy.

Throughout Phobos and this guide, **media** means a photo or a video: either kind of file it keeps.

## What you can do

- 🖼️ **Browse everything in one place**: your whole library, newest first, grouped by the day each one was taken.
  Jump back to any year in one click, and switch between all items, only photos or only videos.
- 🔍 **Look closer**: open any photo or video full screen and flip through with the arrow keys.
- ❤️ **Favorites, albums and tags**: keep your best shots handy and group trips, birthdays or
  anything you like. Media can be in several albums without taking up extra space, and
  once it's in an album it leaves the main Library so you can see what's left to sort.
  While you type a new album's name, albums with a matching name show up so you can add to
  one of them instead.
- 📍 **Places**: photos and videos with GPS get a place name (city, region, country), looked
  up on your own computer. Show only one country or city, or type a place in by hand.
- 🧑‍🤝‍🧑 **People & pets**: draw a box around a face in a photo and say who it is – any name
  you like, for people or animals – and see all of their pictures together. Tag yourself as
  the built-in **You**. With a face detector set up, Phobos finds the faces in a whole album
  or a selection for you. They're tagged **Unknown** until you name them, one face at a time.
- 🔎 **Search** by file name, description, place, person, tag, camera or date (try `2023-07`).
- ✂️ **Crop and rotate photos**: drag a box, pick a shape like Square or 16:9, turn or flip the
  photo, straighten a crooked horizon, or let Phobos trim the black borders around screenshots for you. Your original is kept in the Trash, just in case.
- 🔁 **File formats**: every photo and video shows its format (JPEG, HEIC, MOV...), and you can
  show just one format. Select some and **Convert** them: photos to JPEG, PNG, WebP, AVIF or
  HEIC, videos to MP4 or WebM (with ffmpeg). The copy keeps the date, place, people, tags and
  albums, and the original waits in the Trash.
- 📊 **Metrics and cleanup**: see how big your library is and how it grew over the years, and
  find things you might not want to keep: screenshots with black borders, screenshots of
  several monitors at once (keep just one screen), screenshots of Instagram posts (keep just
  the picture), blank or broken shots, empty or tiny files, accidental 1-second videos and
  your largest files. Phobos keeps two running counts: all the storage you deleted for good,
  and how much cleaning up and converting saved you, broken down by what you removed.
- 🧭 **No duplicates**: import the same photo twice (even under another name) and Phobos
  notices. It can show you which files it skipped and what they matched.
- 🗑️ **A safety net**: deleted items wait in the Trash until you empty it.
- 📅 **Fix wrong dates**: some files don't remember when they were taken. Correct them in a few clicks.
- ❓ **Built-in Help** for when you're not sure, and an **Exit** button (the door, top right)
  that closes Phobos when you're done.

It understands JPEG, PNG, WebP, GIF, HEIC/HEIF (iPhone photos), AVIF, TIFF and BMP, plus
MP4, MOV, WebM, MKV, AVI, 3GP and MTS videos.

## Getting started

### Windows

No WSL, Docker or `make` needed.

1. **Install Git and Python**, once (skip this if you have them). Open **PowerShell** and run:

   ```powershell
   winget install Git.Git Python.Python.3.13
   winget install Gyan.FFmpeg      # optional: thumbnails and details for videos
   ```

2. **Get Phobos.** Close PowerShell and open it again. It starts in your user folder, a good
   place for Phobos (avoid *Documents* if OneDrive syncs it). Run:

   ```powershell
   git clone https://github.com/trOOnies/phobos.git phobos-app
   ```

   The folder is called `phobos-app` because `Phobos`, in your user folder, is where your photos
   go.

3. **Start it.** In the new `phobos-app` folder, double-click **`Start Phobos.bat`**. The first
   time it installs Phobos (a minute or so). Then Phobos opens in your browser.

Leave the black window open while you use Phobos: the **door**, at the top right of the app, stops
Phobos and closes the window.

- **Next time**, just double-click `Start Phobos.bat`. For a shortcut on the desktop, right-click
  it and pick *Send to* > *Desktop (create shortcut)*.
- **To update**, close Phobos and double-click **`Update Phobos.bat`**.
- **If another program uses its port**, `Start Phobos.bat` says so: start it from PowerShell, in
  the `phobos-app` folder, with `& '.\Start Phobos.bat' --port 8105`.

### Linux (and WSL)

**1. Install it** (only the first time). In the terminal (the Ubuntu one, on WSL), inside the
Phobos folder (you need [uv](https://docs.astral.sh/uv/), which installs the right Python for you):

```bash
make install                 # uv sync
sudo apt install ffmpeg      # optional: thumbnails and details for videos
```

**2. Start it:**

```bash
make serve                   # or: uv run phobos-web (--open opens the browser too)
```

**3. Open <http://localhost:8005>** in Firefox, Chrome or Edge (on Windows, if you use WSL).

### Both on the same computer

A copy on Windows and one in WSL each have **their own library**. To have the photos of one in
the other, import its library folder there (from Windows, the one of WSL is at
`\\wsl.localhost\<your distro>\home\<you>\Phobos`): dates come along, but albums, people and
tags don't. Don't make both use the same `data_dir`: SQLite can't share it safely between Windows
and WSL.

Windows also sees what runs in WSL: if the WSL copy is already running on the same port,
`Start Phobos.bat` opens that one. Use another port to run both at once.

### Bring in your photos

From the **Import** page:

- **Choose folder** lets you pick a folder on your computer. Your Pictures and OneDrive
  folders and every Windows drive are one click away.
- Or paste a folder path straight from Windows Explorer, like `C:\Users\you\Pictures`.
- Or just drag photos and folders onto the page.
- **Zip files** work too: photos and videos inside them are taken out for you, whether you
  drop the zip on the page or it's in a folder you import. Suspicious zips (password-protected,
  "zip bombs", zips inside zips) are skipped safely.

To put it all in an album, click **Choose album** at the top of the page before importing, and
pick one or name a new one (it's created when the import starts). Media that was already in your
library is added to the album too, unless it's in the Trash.

When you're done, click the **door** in the top right corner to close Phobos. Next time,
start it the same way.

## Where your photos are kept

| What | Where (by default) | |
|------|--------------------|---|
| Your library | `~/Phobos` (on Windows, `C:\Users\you\Phobos`) | Ordinary folders by year and month. You can open them without Phobos. |
| Albums, tags, favorites and thumbnails | `~/.local/share/phobos` (on Windows, `C:\Users\you\AppData\Local\phobos`) | Phobos' database and picture cache. |

If you use WSL, from Windows the library is at `\\wsl.localhost\<your distro>\home\<you>\Phobos`. The
Import and Help pages show you the exact path.

### Please keep a backup

Copy your library and database somewhere safe from time to time. On Windows, copy the `Phobos`
folder of your user folder with Explorer, and download the database from *Where are my files?* in
the Help, or copy it from PowerShell, in the `phobos-app` folder:

```powershell
.venv\Scripts\phobos backup-db D:\Backups\phobos.db      # safe while Phobos is running
```

The Ubuntu side of WSL lives in a single virtual disk file that Windows backup tools
(File History, OneDrive) don't see, so there it matters even more:

```bash
uv run phobos backup-db ~/backups/phobos-$(date +%F).db   # safe while Phobos is running
rsync -a ~/Phobos/ /mnt/d/Backups/Phobos/                 # your photos and videos
```

Phobos also copies the database when it closes, to `backups/` in its data folder (the
[table above](#where-your-photos-are-kept)): one copy a day, the last 14 kept. Closing its window instead
of using the door skips it. To go back to one, close Phobos and put it in place of `phobos.db`,
with that name.

Prefer to keep the photos on another drive? Create `~/.config/phobos/config.yaml` (on Windows,
`C:\Users\you\.config\phobos\config.yaml`) with:

```yaml
library_dir: D:\Phobos        # under WSL: /mnt/d/Phobos
```

Under WSL, importing gets a little slower, but browsing stays fast, and the database always
stays on the Ubuntu side, where it is quick and reliable.

Added files to the library folder by hand, or lost the database? **Rescan library** on the
Import page finds new files and rebuilds what it can. Albums, tags and favorites only
live in the database, so do back it up.

## Handy shortcuts

| Where | Keys |
|-------|------|
| Library | `/` search · `Ctrl`+click or `Shift`+click to select · `Ctrl+A` select all · `Esc` clear |
| Thumbnails | arrows / `Home` `End` move · `Enter` open · `X` select · `Shift`+arrows select while moving · `F` favorite · `A` add to album · `P` place · `Del` trash (on the selection, or the focused thumbnail) · in Trash: `R` restore, `Del` delete forever |
| Viewer | `←` `→` previous / next · `F` favorite · `I` details · `T` tag a person or pet · `A` add to album · `E` crop & rotate · `Del` trash · `Esc` close |
| Cropping | `[` `]` rotate left / right · Straighten slider (double-click: 0°) · aspect ratio menu locks the shape · `X` portrait / landscape · `Shift`+drag keeps the shape in Free · arrows move · `Shift`+arrows resize |

## Settings

Every setting is optional. See [`config.example.yaml`](config.example.yaml) for the full
list (library location, port, thumbnail size, time zone...). Copy it to
`~/.config/phobos/config.yaml` or pass `--config`. `PHOBOS_LIBRARY_DIR` and
`PHOBOS_DATA_DIR` override the two paths.

Phobos has no login, so it only answers to this computer's own names (`localhost`, `127.0.0.1`,
`::1`) and its `--host`. To open it from another device, with `--host 0.0.0.0`, list the names or
addresses you'll use in `PHOBOS_ALLOWED_HOSTS` (separated by commas, or `*` for any) or in
`allowed_hosts` in the config: anyone who can reach it can then see and change your photos.

Phobos also has a command line:

```bash
uv run phobos-web [--config FILE] [--host H] [--port P] [--open] [--reload]
uv run phobos import "C:\Users\you\Pictures\2019"    # same as the Import page
uv run phobos import ~/trip --album "Summer trip"    # into an album (created if needed)
uv run phobos rescan
uv run phobos info
uv run phobos backup-db DEST
```

On Windows, run it from PowerShell, in the `phobos-app` folder, with `.venv\Scripts\phobos` for
`uv run phobos`.

## Finding faces

Phobos doesn't recognise faces itself. It can ask a small detection server that you run
yourself, built on any face detector you like (RetinaFace, InsightFace, OpenCV, face_recognition...).
Give its address in the config:

```yaml
detectors:
  faces: http://127.0.0.1:8010/detect
```

Then **Find faces** appears on selected photos, on albums and in the viewer. Each face found
is tagged **Unknown** until you name it under *People › Unknown › Faces to name*.

The server receives `POST` `multipart/form-data` with `image` (the upright photo as a JPEG)
and `kind` (`faces`). It answers with JSON:

```json
{"detections": [{"box": [left, top, right, bottom], "score": 0.98, "label": "face"}]}
```

Boxes are in pixels of the JPEG it was sent (`{"x", "y", "w", "h"}` works too); `score` and
`label` are optional.

A server on your own computer can read the photo from disk instead, which saves encoding
and sending it. Set `detector_input: path` (refused unless every detector is on `localhost`
or `127.0.0.1`), or `auto` to send the path to a local server and the picture to any other.
The server then gets JSON: `{"kind": "faces", "path": "/home/you/Phobos/2024/07/….jpg",
"width": 4032, "height": 3024}`. The file is always upright and in a common format: the
original when it already is, otherwise Phobos' cached preview (for HEIC, TIFF or photos
stored sideways). The answer is the same, in pixels of that file. The server has to see
the same paths, so a server in Docker needs the library and `data_dir` mounted at the
same place. `POST /api/media/<id>/detect?kind=faces` asks about one photo and
returns the boxes as fractions of the picture, without tagging anyone. See
[`src/phobos/detect.py`](src/phobos/detect.py) for the details.

## Privacy

Phobos only listens on your own computer (`127.0.0.1`), so other devices can't reach it.
It also refuses requests that other websites open in your browser try to send it, so they
can't show your photos either: only plain links to it work. Your pictures are never uploaded anywhere, and place names are looked up offline with a
built-in list of towns, so your locations never leave your computer either. The one
exception is a face detector you set up yourself: photos are sent to the address you give.
Phobos warns you at startup if that address isn't on your own computer.

## For the curious: how it's built

- **Backend:** Python with FastAPI and SQLite. Pillow and pillow-heif handle images, and
  `ffmpeg`/`ffprobe` handle video (a built-in MP4/MOV reader finds dates when ffprobe is missing).
- **Frontend:** plain HTML, CSS and JavaScript. No framework, no build step, nothing to
  `npm install`. It follows your system's light or dark theme, unless you pick one with the sun and moon
  button, and works in a half-width window.
- **Dates** come from the camera's EXIF data, then the video's own tags, then patterns in the
  file name (`IMG_20240715_143012`, `PXL_…`, `Screenshot_…`, WhatsApp `IMG-20240715-WA…`),
  and finally the file's modified time.
- **Duplicates** are spotted by content (SHA-256), so renamed copies are caught too.
- **Previews** are made on demand, so HEIC and TIFF show in any browser. Videos stream with
  seeking; formats the browser can't play offer a download instead.
- **Places** come from a bundled list of ~65,000 towns
  ([GeoNames](https://www.geonames.org), CC BY 4.0; rebuild it with `scripts/build_places.py`).
  The nearest town within 100 km is used.
- **Edits** write a new file. The original is only moved to the Trash if you choose to.
- **Conversions** use Pillow (with pillow-heif) for photos and ffmpeg for videos: libx264 and
  AAC for MP4, VP9 and Opus for WebM. A video whose streams already fit the new format is
  repackaged without re-encoding. Photos are saved upright, keeping their EXIF and colour profile.

```
src/phobos/
  config.py     settings (YAML + environment)
  db.py         SQLite connection, schema migrations, backup
  repo.py       queries (media, albums, tags, people, places, timeline, metrics, cleanup)
  places.py     offline GPS -> city / region / country lookup (data/ holds the town list)
  metadata.py   EXIF / video / file name date extraction
  thumbs.py     thumbnails and previews (WebP cache keyed by content hash)
  analysis.py   black-border and blank-shot detection for the cleanup tool
  detect.py     asks a detection server (set up in the config) where the faces are
  formats.py    file formats by extension, and which ones photos and videos can be converted to
  library.py    import, duplicates, cropping, purge, rescan, uploads
  jobs.py       background imports, rescans, face finding and conversions, with progress
  web/          FastAPI app, JSON API, page template and static JS/CSS
tests/          pytest suite
```

### Development

```bash
make test      # pytest with coverage
make lint      # ruff check --fix
make format    # ruff format
make check     # all of the above, without modifying files
```

GitHub Actions runs the tests, the linter and the format check on Linux and Windows, with Python
3.10 and 3.13 (`.github/workflows/tests.yml`). The `.bat` files are checked out with Windows line endings,
which `cmd` needs, whatever the system (`.gitattributes`).

## License

Phobos is free software under the [GNU General Public License v3.0](LICENSE) or any later version.
Source code and issues: <https://github.com/trOOnies/phobos>.
