# Second Shooter

Offline photo culling for Windows. Second Shooter groups the bursts in a shoot, shows two frames side by side at
100% and exports the keepers to a CSV file. Photos are only read; they are never changed, moved or uploaded.

Status: import, grouping, side-by-side compare and CSV export work (milestone 1). Preference learning and ranking
(milestone 2) and the field test (milestone 3) are not built yet.

## Requirements

- Windows 11, 64-bit. No GPU required; the DINOv2 model runs on the CPU.
- Python 3.11, 64-bit, with the `py` launcher (`py -3.11 --version`). The python.org installer includes it.
- Node.js 22.12 or newer, to fetch Electron and build the window.
- Git.
- About 1.6 GB of disk space: 1.1 GB of Python packages (mostly PyTorch), 0.4 GB for Electron and 88 MB for the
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

The install has to be editable (`-e`), since the Python package looks for the window in the `app` folder next to
its source. `npm ci` downloads Electron and builds the window.

Then download the DINOv2 model once (about 88 MB, from Hugging Face):

```powershell
.\.venv\Scripts\python -m second_shooter --get-model
```

The download is checked against a fixed checksum and stored in `%LOCALAPPDATA%\SecondShooter\models`. Without the
model, photos are grouped by time only and the status line shows the command above.

## Usage

From the `second-shooter` folder:

```powershell
.\.venv\Scripts\python -m second_shooter                             # empty window
.\.venv\Scripts\python -m second_shooter --demo $env:TEMP\ss-demo    # demo shoot, see below
.\.venv\Scripts\python -m second_shooter D:\path\to\project          # open a project folder
```

**Project > New...** asks for the photo folder, then for an empty folder for the project, which must not be inside
the photo folder or a code repository. Thumbnails appear while the import runs. **Project > Open...** opens an
existing project.

Edits are saved as they are made. Close the window or choose **Project > Quit** to stop; reopening the project
restores the groups and keep marks.

## Keys

Contact sheet:

| Key | Action |
|---|---|
| Arrows | move between photos |
| Page Up / Page Down | previous / next group |
| Home / End | first / last photo |
| K | keep / unkeep the photo |
| S | split: this photo starts a new group |
| M | merge this group with the one above |
| N | next close call (a join or cut the grouping was unsure about) |
| Enter | compare this photo with the next in its group |
| Ctrl+Z / Ctrl+Y | undo / redo, also after reopening |
| Ctrl+E | export the keepers |
| F5 | rescan the photo folder |
| Ctrl+N / Ctrl+O | new / open project |

Compare view (the left photo is the favourite):

| Key | Action |
|---|---|
| Left / Right | step the right side through the group |
| Up | make the right photo the favourite |
| Z, or a click | fit / 100% at that spot |
| Drag | pan both photos together (Shift+drag: one side) |
| 1 / 2 | keep / unkeep the left / right photo |
| Esc | back to the contact sheet |

## Files

- Photos: read only.
- The project folder: `project.sqlite` (groups, manual edits, keep marks), `cache\thumbs` and `exports`.
- **Ctrl+E** writes `exports\keepers-YYYY-MM-DD-HHMMSS.csv` with three columns: `photo_id` (stable, derived from the
  file contents), `path` (relative to the photo folder) and `status` (`ok`, or `missing` if the file is gone).
- The model: `%LOCALAPPDATA%\SecondShooter\models`.

After the install and `--get-model` no network access is needed. A full run from import to export has been tested
with the network off.

## Tests

```powershell
.\.venv\Scripts\python -m pytest -q
```

The window tests build `app` and drive the real window hidden, so `npm` has to be on PATH. Tests that need the model
are skipped until `--get-model` has run. After editing the TypeScript in `app\src`, rebuild with
`cd app; npm run build; cd ..`; the app does not start with an out-of-date build.

## Demo

```powershell
.\.venv\Scripts\python -m second_shooter --demo $env:TEMP\ss-demo
```

This generates a synthetic shoot in `ss-demo\photos`, creates its project in `ss-demo\project` and opens it. Running
the same command again reopens the project with its edits.

The shoot has 61 photos from two cameras, plus a copy of one photo and 2 broken files. It includes the hard cases: a
walk and its retake, a new pose 1 s after another, a quick retake, a slow walk with a 2.6 s pause, a single photo on
its own, a rotated photo, a photo with no capture time, the same file names on two cards and a second camera whose
clock runs 90 s fast.

## How grouping works

Bursts are found per camera, by capture time first and then by look. A photo joins the group above when it was taken
at most 2 s after the previous photo, the group stays within 6 s, and the DINOv2 model rates it similar (cosine
similarity of at least 0.5) to both the previous photo and the group's first. Time finds the burst, the 6 s cap keeps
a slow walk from running into the next set-up, and the look check keeps a new scene shot right after from joining.
Manual splits and merges are stored apart from the automatic groups and always take precedence.

In the demo, the 7.5 s walk is cut by the cap and its last 3 frames end up in the retake's group. To fix it, press S
on the retake's first frame, then M on one of the walk's last 3 frames.

## Comparing grouping methods

On an unedited demo with the model installed, switch the **Groups** menu between **Group by time only**,
**Group by time and look (perceptual hash)** and **Group by time and look (DINOv2 model)**. The status line shows the
group count: 10, 16 and 10. On these generated photos DINOv2 groups the same way as time alone, while the perceptual
hash breaks the walks into pieces. On 20 public camera sample photos the hash split all 3 bursts into single photos
and DINOv2 kept them whole.

## Roadmap

- Milestone 2: learn a photographer's preferences from side-by-side picks, rank each group and show close
  alternatives.
- Milestone 3: a field test on labelled real shoots, with instructions.
- An installer. For now the app runs from the clone.

## License

Apache License 2.0, see [LICENSE](LICENSE). The DINOv2 model (`facebook/dinov2-small`) is also Apache 2.0; it is
downloaded by `--get-model` and not included in this repository.
