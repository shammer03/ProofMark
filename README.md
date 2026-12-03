# ProofMark

Darkroom contact-sheet proofing with wax grease-pencil marks (Fedora, PySide6).

![A roll on the contact sheet, marked up with the grease pencil](docs/screenshots/contact-sheet.png)

## Run
    sudo dnf install python3-pyside6 python3-pillow perl-Image-ExifTool
    pip install --user rawpy        # optional, for RAW files (Fedora has no python3-rawpy package)
    python3 proofmark.py            # python3 proofmark.py --version

## If ProofMark won't start or crashes
- Problems are recorded in `~/.config/proofmark/crash.log`. Attach it to an issue on GitHub.
- If a library is missing, ProofMark says which `dnf install` command fixes it.
- After it closes unexpectedly, ProofMark asks before reopening the previous rolls (the default is No).
- After upgrading to a new Fedora version, reinstall rawpy: `pip install --user rawpy`.
- To see errors as they happen, run it from a terminal: `python3 proofmark.py`

## Jobs: one shoot over several rolls
File ▸ New Job… (Ctrl+J) puts the starred frames of several rolls on one sheet, so you can compare
a frame on Portra 400 with one on Portra 800 without switching tabs.

- Nothing is copied or moved. The job saves one file, `.proofmark-job.json`, in its own folder,
  which must be outside the roll folders.
- Each frame keeps its roll's film, gear and number. The film strip reads `063·14A`.
- Stars, marks and labels given on the job are the same as on the roll: a roll open in its own tab
  shares the very same frames, and the sidecars are written with that roll's film and gear.
- Refresh Job adds frames starred since. Frames already on the job stay until it is reopened.
- Frame ▸ Group Similar Shots puts look-alike frames side by side (Ctrl+Z undoes it).
- Export Selects from a job puts the client's picks from every roll in one folder.

## Star rounds and your RapidRAW edits
- Toolbar 1★–5★ starts a round: review the photos at that star level and press **K** on the keepers
  (one star more; K again takes it back). Kept photos dim with a green ▲, unseen ones carry an amber dot.
  **Next Round** lights up once every photo has been looked at, and only moves on when you click it.
- **Group Similar** (toolbar) puts look-alike shots side by side; press it again for the old order.
- **Ctrl+R** opens a photo in RapidRAW. Stars you change there come back when you return to ProofMark.
- View ▸ Show My RapidRAW Edits shows your edit instead of the plain scan: RapidRAW's own edited
  preview (EDIT tag, needs `pip install --user blake3`), else a copy you exported (EXPORT tag,
  View ▸ Exported Edits Folder…), else the scan. Only read, never written.

## Your files are never modified
ProofMark is non-destructive, like RapidRAW. For `photo.jpg` it writes only sidecars next to it:

- `photo.jpg.pmdata` — ProofMark's grease marks, rating, film and gear (JSON)
- `photo.jpg.rrdata` — RapidRAW's sidecar. ProofMark only adds Artist, Copyright and a
  "Film · Camera · Lens" UserComment to its `exif` section; RapidRAW applies them when it exports.
  Your RapidRAW edits, rating and tags are kept, and a field you change in RapidRAW is never overwritten.
- `photo.xmp` — rating and marks for other apps (an existing `.xmp` from another app is left alone)
- `.proofmark-roll.json` in the roll folder — roll title, shot date, lab, keywords, notes and frame order

exiftool is optional: it is only used to read RAW files' EXIF the first time a `.rrdata` is created.

## Tests
    python3 release.py test       # or: python3 -m unittest discover -s tests

The tests draw off screen and use a throw-away home folder, so they never touch your settings,
photos or Desktop. Every release bump runs them first.

## Release workflow
    ./release.py bump minor "What changed"    # version, build number, changelog, spec + AppStream
    git commit -am "Release vX.Y.Z" && git tag vX.Y.Z && git push --tags
    ./release.py build                        # dist/: attach proofmark.py + .sha256 to the GitHub release
    ./release.py icon                         # redraws packaging/proofmark-512.png

Set `UPDATE_REPO = "owner/repo"` in proofmark.py (or Settings ▸ Updates) to enable in-app update checks.

Licence: GPL-3.0-or-later, © 2026 S. Hambrick (see `LICENSE`).
