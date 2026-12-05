# Second Shooter

An offline Windows desktop app for culling a photo shoot. It groups each burst of photos, shows two frames side by
side at 100%, lets you mark the keepers and exports them to a CSV file. It only reads your photos: it never changes,
moves or uploads them.

Status: Milestone 1 (cull a shoot) works. Learning your preferences (Milestone 2) and the field test (Milestone 3) are
not built yet.

## What you need

- Windows 11, 64-bit. No GPU needed: the look model runs on the CPU.
- Python 3.11, 64-bit: `py -3.11 --version` must work (the python.org installer adds the `py` command).
- Node.js 22.12 or newer, from nodejs.org (fetches and builds the window).
- Git.
- About 1.6 GB of disk: 1.1 GB of Python packages (PyTorch is most of it), 0.4 GB for Electron, 88 MB for the look
  model.

## Install

In Windows PowerShell:

```powershell
git clone https://github.com/surajdataknight/second-shooter.git
cd second-shooter
py -3.11 -m venv .venv
.\.venv\Scripts\python -m pip install -e ".[dev]"
cd app; npm ci; cd ..
```

Keep the `-e`: the app finds its window in the `app` folder next to its code. `npm ci` downloads Electron and builds
the window.

Then, once, get the look model that compares photos when grouping (DINOv2, about 88 MB, from Hugging Face):

```powershell
.\.venv\Scripts\python -m second_shooter --get-model
```

It is checked against a fixed checksum and kept in `%LOCALAPPDATA%\SecondShooter\models`. Without it the app still
works and groups by time alone; the status line shows this command.

## Start and stop

From the `second-shooter` folder, one of:

- `.\.venv\Scripts\python -m second_shooter`: an empty window. **Project > New...** asks for the folder of photos,
  then for an empty folder for the project (not inside the photo folder or a code repository). Thumbnails show while
  the import runs.
- `.\.venv\Scripts\python -m second_shooter --demo $env:TEMP\ss-demo`: a made-up shoot, to try the app (see
  [Milestone 1](#milestone-1-try-it)).
- `.\.venv\Scripts\python -m second_shooter D:\path\to\project`: opens a project folder, as
  **Project > Open...** does.

Every change is saved as you make it. To stop, close the window or choose **Project > Quit**. Opening the project
again brings back your groups and keep marks.

## Keys

On the contact sheet:

| Key | What it does |
|---|---|
| Arrows | move between photos |
| Page Up / Page Down | previous / next group |
| Home / End | first / last photo |
| K | keep / unkeep the photo |
| S | split: this photo starts a new group |
| M | merge this group with the one above |
| N | next close call: a join or cut the grouping was unsure about |
| Enter | compare this photo with the next in its group |
| Ctrl+Z / Ctrl+Y | undo / redo, also after reopening |
| Ctrl+E | export the keepers |
| F5 | rescan the photo folder |
| Ctrl+N / Ctrl+O | new / open project |

In the compare view the left photo is your favourite:

| Key | What it does |
|---|---|
| Left / Right | step the right side through the group |
| Up | make the right photo the favourite |
| Z, or a click | fit / 100% at that spot |
| Drag | pan both photos together (Shift+drag: one side) |
| 1 / 2 | keep / unkeep the left / right photo |
| Esc | back to the contact sheet |

## Where files go

- Your photos: only read.
- The project folder you chose: `project.sqlite` (groups, your edits, keep marks), `cache\thumbs` and `exports`.
- **Ctrl+E** writes `exports\keepers-YYYY-MM-DD-HHMMSS.csv` with three columns: `photo_id` (stable, from the file's
  contents), `path` (relative to the photo folder) and `status` (`ok`, or `missing` if the file is gone).
- The look model: `%LOCALAPPDATA%\SecondShooter\models`.

After the install and `--get-model` the app needs no network. It has been run from import to export with the network
switched off.

## Tests

```powershell
.\.venv\Scripts\python -m pytest -q
```

The window tests build `app` and drive the real window hidden, so they need `npm` on PATH. Tests that need the look
model are skipped until `--get-model` has run. After changing the TypeScript in `app\src`, rebuild with
`cd app; npm run build; cd ..`; the app will not start with an old build.

## Milestone 1: try it

**Demo:** `.\.venv\Scripts\python -m second_shooter --demo $env:TEMP\ss-demo` draws a made-up shoot in
`ss-demo\photos`, makes its project in `ss-demo\project` and opens it. It has 61 photos from two cameras, plus a copy
of one photo and 2 broken files, and the hard cases on purpose: a walk and its retake, a new pose 1 s after another, a
quick retake, a slow walk with a 2.6 s pause, a singleton, a rotated photo, a photo with no capture time, the same
file names on two cards and a second camera whose clock is 90 s fast. Running the command again opens the same
project with your edits.

**One design decision, in plain words:** a burst is suggested from time first, then look, for each camera. A photo
joins the group above when it was taken at most 2 s after the previous one, the group stays within 6 s, and the look
model finds it alike (similarity at least 0.5) to both the previous photo and the group's first. Time finds the
burst; the 6 s cap stops a slow walk running into the next set-up; the look check stops a new scene shot right after
from joining. Your splits and merges are kept apart from the automatic groups and always win. In the demo the 7.5 s
walk is cut by the cap and its last 3 frames join the retake: press S on the retake's first frame, then M on the
walk's last 3.

**One experiment you can change:** on a demo you have not edited, with the look model installed, open the
**Groups** menu and switch between **Group by time only**, **Group by time and look (perceptual hash)** and
**Group by time and look (DINOv2 model)**. The status line shows the group count: 10, 16 and 10. On these drawn
photos DINOv2 groups like time alone and the hash cuts the walks into pieces. On 20 public camera sample photos the
hash cut all 3 bursts into single photos and DINOv2 kept them whole.

## Not built yet

- Milestone 2: learn your preferences from side-by-side choices, rank each group and show close alternatives.
- Milestone 3: the field test on your own labelled shoots, with its instructions.
- An installer: run the app from the clone as above.

## License

Apache License 2.0, see [LICENSE](LICENSE). The look model `facebook/dinov2-small` is also Apache 2.0; it is
downloaded by `--get-model`, not included in this repository.
