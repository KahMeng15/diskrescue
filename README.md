# diskrescue

Find files with I/O errors on a failing disk, isolate them into a
`_Problematic` folder, and recover them with GNU `ddrescue` — one command.

The source volume is only ever **read**. Nothing is written to it except the
moves into `_Problematic` (skip with `--no-isolate` or preview with `--dry-run`).

## Requirements

- Python 3 (macOS builtin is fine)
- `ddrescue` — `brew install ddrescue` (optional; recovery stage warns if missing)
- `exiftool` — `brew install exiftool` (optional; extracts embedded JPEG previews)

## Usage

### Interactive mode (recommended)

Run with no arguments — a wizard walks you through everything, and you can
**drag folders from Finder into the terminal** at any path prompt (the path
pastes automatically, quotes and escapes are cleaned up):

```bash
python3 diskrescue.py
```

The wizard asks: what to do (full workflow / audit only / dry run / resume
from report), the folder to scan, optional extension filter, output folder,
whether to isolate, and shows a confirmation plan before starting.

### Command-line mode

```bash
# Full workflow: audit -> isolate -> recover
python3 diskrescue.py /Volumes/KMENG-2TB-B/DCIM

# Audit only, print what would be moved/recovered
python3 diskrescue.py /Volumes/KMENG-2TB-B/DCIM --dry-run

# Only scan ARW and JPG files
python3 diskrescue.py /Volumes/KMENG-2TB-B/DCIM --ext arw,jpg

# Resume from a previous audit report (skips the audit stage)
python3 diskrescue.py /Volumes/KMENG-2TB-B/DCIM --report ~/Desktop/diskrescue/diskrescue_audit_*.jsonl

# Audit + recover, but don't move anything on the source volume
python3 diskrescue.py /Volumes/KMENG-2TB-B/DCIM --no-isolate
```

## Stages

1. **Audit** — reads every file in 1 MiB chunks, sequentially, and classifies
   it `OK` / `SLOW` (>0.5 s per chunk) / `READ_ERROR`. Results stream to a
   timestamped JSONL report and are flushed after every file, so Ctrl+C is safe.
2. **Isolate** — moves each `READ_ERROR` file to
   `<root>/_Problematic/<original relative path>/`, preserving folder structure.
   Never overwrites.
3. **Recover** — runs `ddrescue -n` (first pass, no retries) sequentially on
   each isolated file, writing to:
   - `Recovered/<original path>/` — cloned files
   - `Maps/<name>.map` — per-file ddrescue mapfiles
   - `Logs/<name>.log` — per-file ddrescue logs

   After each successful clone it prints recovery percentage and any bad
   regions from the mapfile, and extracts embedded JPEG previews with
   `exiftool` when available.

## Safety behavior

- Sequential reads only — no parallel load on a struggling drive.
- Existing reports, mapfiles and outputs are never overwritten; re-runs skip.
- Ctrl+C at any stage preserves completed audit lines, mapfiles and partial clones.
- Files whose original path falls outside the scan root are skipped, not moved.
- SLOW files are reported but not isolated or recovered — only hard READ_ERRORs are.

## Notes from real-world use

- If the drive becomes unresponsive (`diskutil` hangs, Finder freezes), stop
  testing — don't force-unmount or repeatedly retry reads. Recovery beats repair.
- `--dry-run` first is cheap insurance; the audit stage itself is the slow part.
- A 99%+ recovered RAW may still show artifacts (e.g. a black line) — check the
  embedded preview, which often survives, and try Sony Imaging Edge / RawTherapee
  on partial clones before giving up.
