#!/usr/bin/env python3
"""
diskrescue — find, isolate, and recover files with I/O errors on a flaky disk.

Three sequential stages:
  1. AUDIT   — read every file in 1 MiB chunks, classify OK / SLOW / READ_ERROR,
               stream results to a JSONL report (Ctrl+C safe).
  2. ISOLATE — move READ_ERROR files into <root>/_Problematic/<original path>/.
  3. RECOVER — clone each isolated file with GNU ddrescue into the output
               directory, with per-file mapfiles and logs. Extracts embedded
               JPEG previews with exiftool when available.

The source volume is only ever READ. Nothing is written to it except the
moves into _Problematic (skip with --no-isolate / preview with --dry-run).

Usage:
  Interactive wizard (recommended):
    python3 diskrescue.py
    # drag folders into the terminal at the prompts — paths paste automatically

  Scripted / one-shot:
    python3 diskrescue.py /Volumes/KMENG-2TB-B/DCIM [options]
"""

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from pathlib import Path

CHUNK = 1024 * 1024          # 1 MiB read chunks
SLOW_THRESHOLD = 0.5         # seconds per chunk to flag SLOW

EXCLUDE_DIRS = {"_Problematic", "_Slow"}


# --------------------------------------------------------------------------
# helpers
# --------------------------------------------------------------------------

def have_binary(name):
    return shutil.which(name) is not None


def fmt_bytes(n):
    n = float(n)
    for unit in ("B", "KiB", "MiB", "GiB", "TiB"):
        if n < 1024 or unit == "TiB":
            return f"{n:.2f} {unit}" if unit != "B" else f"{int(n)} B"
        n /= 1024.0


def fmt_secs(s):
    if s >= 3600:
        return f"{int(s // 3600)}h {int((s % 3600) // 60)}m {s % 60:.0f}s"
    if s >= 60:
        return f"{int(s // 60)}m {s % 60:.0f}s"
    return f"{s:.1f}s"


class ProgressBar:
    """Single-line progress bar with elapsed time and ETA, drawn on stderr
    so it never pollutes piped output. Update by setting .done/.total."""

    WIDTH = 28

    def __init__(self, label, total, unit="files"):
        self.label = label
        self.total = max(total, 1)
        self.done = 0
        self.unit = unit
        self.start = time.monotonic()
        self._last_draw = 0.0
        self._active = False

    def update(self, done=None):
        if done is not None:
            self.done = done
        now = time.monotonic()
        if now - self._last_draw < 0.2 and self.done < self.total:
            return  # throttle redraws
        self._last_draw = now
        elapsed = now - self.start
        frac = min(self.done / self.total, 1.0)
        eta = elapsed / frac * (1 - frac) if frac > 0.005 else None
        filled = int(frac * self.WIDTH)
        bar = "█" * filled + "░" * (self.WIDTH - filled)
        line = (f"\r{self.label} [{bar}] {self.done}/{self.total} {self.unit} "
                f"| {fmt_secs(elapsed)} elapsed"
                + (f" | ETA {fmt_secs(eta)}" if eta else " | ETA --"))
        sys.stderr.write(f"{line:<100}")
        sys.stderr.flush()
        self._active = True

    def finish(self, note=""):
        if self._active:
            elapsed = time.monotonic() - self.start
            sys.stderr.write(f"\r{' ' * 100}\r")
            sys.stderr.flush()
            self._active = False
            if note:
                print(f"{self.label}: {note} ({fmt_secs(elapsed)})")
        self.done = self.total


def preflight(recover_wanted=True):
    """Check required optional tools up front, before any work starts."""
    missing = []
    if not have_binary("ddrescue"):
        missing.append(("ddrescue", "brew install ddrescue",
                        "recovers files with unreadable sectors"))
    if not have_binary("exiftool"):
        missing.append(("exiftool", "brew install exiftool",
                        "extracts embedded JPEG previews from recovered photos"))

    if not missing:
        return True

    print("Tool check:")
    for name, install, why in missing:
        status = "MISSING" if name == "ddrescue" or recover_wanted else "optional"
        print(f"  ✗ {name}: not found ({why})")
        print(f"      install: {install}")

    if not recover_wanted:
        print("  (Recovery is disabled for this run, so ddrescue is not needed.)\n")
        return True

    print()
    return False


def warn(msg):
    print(f"\n⚠️  {msg}\n")


def parse_mapfile(map_path):
    """Parse a ddrescue mapfile -> (recovered_bytes, bad_bytes, bad_regions)."""
    recovered = 0
    bad = []
    with open(map_path, encoding="utf-8") as f:
        for line in f:
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            parts = line.split()
            if len(parts) != 3:
                continue
            try:
                pos, size = int(parts[0], 16), int(parts[1], 16)
            except ValueError:
                continue
            status = parts[2]
            if status == "+":
                recovered += size
            elif status in ("-", "*"):
                bad.append((pos, size, status))
    return recovered, sum(s for _, s, _ in bad), bad


def strip_path_quotes(text):
    """Clean up a pasted path: strip surrounding quotes and trailing slash.
    macOS Finder/terminal drag-and-drop often wraps paths in quotes or
    backslash-escapes spaces."""
    text = text.strip()
    if (text.startswith('"') and text.endswith('"')) or \
       (text.startswith("'") and text.endswith("'")):
        text = text[1:-1]
    text = text.replace('\\ ', ' ').strip()
    return os.path.expanduser(text)


# --------------------------------------------------------------------------
# interactive prompts
# --------------------------------------------------------------------------

def ask_path(prompt, must_exist=True, is_dir=False, default=None):
    """Prompt for a path. Supports drag-and-drop from Finder/terminal.
    Empty input accepts `default` (a Path or None to keep asking)."""
    while True:
        try:
            raw = input(prompt).strip()
        except EOFError:
            sys.exit("\nAborted.")
        if not raw:
            if default is not None:
                print(f"  ✓ {default}\n")
                return Path(default)
            print("  Please paste or type a path (drag a folder into this "
                  "terminal window), or enter a path explicitly.\n")
            continue
        path = Path(strip_path_quotes(raw))
        if must_exist and not path.exists():
            print(f"  ✗ Not found: {path}\n")
            continue
        if must_exist and is_dir and not path.is_dir():
            print(f"  ✗ Not a directory: {path}\n")
            continue
        print(f"  ✓ {path}\n")
        return path


def ask_choice(prompt, options, default=1):
    """options: list of (label, description). Returns 1-based index choice."""
    print(prompt)
    for i, (label, desc) in enumerate(options, start=1):
        marker = " (default)" if i == default else ""
        print(f"    [{i}] {label}{marker}")
        if desc:
            print(f"        {desc}")
    while True:
        try:
            raw = input(f"Choose 1-{len(options)} [default {default}]: ").strip()
        except EOFError:
            sys.exit("\nAborted.")
        if not raw:
            return default
        if raw.isdigit() and 1 <= int(raw) <= len(options):
            return int(raw)
        print("  ✗ Enter a number from the list.\n")


def ask_yes_no(prompt, default_yes=True):
    suffix = "[Y/n]" if default_yes else "[y/N]"
    while True:
        try:
            raw = input(f"{prompt} {suffix}: ").strip().lower()
        except EOFError:
            sys.exit("\nAborted.")
        if not raw:
            return default_yes
        if raw in ("y", "yes"):
            return True
        if raw in ("n", "no"):
            return False
        print("  ✗ Please answer y or n.")


def interactive_mode():
    """Full wizard: prompts for everything, drag-and-drop friendly."""
    print("=" * 62)
    print(" diskrescue — interactive mode")
    print(" Tip: drag any folder into this terminal window to enter its path.")
    print("=" * 62)
    print()

    mode = ask_choice(
        "What would you like to do?",
        [
            ("Full workflow", "audit → isolate → recover (recommended)"),
            ("Audit only", "just find problem files, change nothing"),
            ("Dry run", "audit, then only print the isolate/recover plan"),
            ("Resume from report", "skip audit, use an existing JSONL report"),
        ],
        default=1,
    )

    # -- scan source -------------------------------------------------------
    root = ask_path("Folder to scan (drag it here): ", must_exist=True,
                    is_dir=True)

    # -- existing report for resume mode -----------------------------------
    report_path = None
    if mode == 4:
        report_path = ask_path("Path to the JSONL report (drag it here): ",
                               must_exist=True)

    # -- extensions ---------------------------------------------------------
    ext = ""
    if ask_yes_no("Filter by file extension (e.g. only .ARW)?", default_yes=False):
        ext = input("Comma-separated extensions (e.g. arw,jpg): ").strip()
        ext = ",".join(e.strip().lstrip(".") for e in ext.split(",") if e.strip())
    print()

    # -- output dir ---------------------------------------------------------
    default_out = Path.home() / "Desktop" / "diskrescue"
    out_dir = ask_path(
        f"Output folder for report + recovered files (drag it here, "
        f"or press Enter for {default_out}): ",
        must_exist=False, is_dir=True, default=default_out)
    print()

    # -- isolation ----------------------------------------------------------
    isolate = True
    if mode in (1, 2, 3, 4):
        if mode == 2:          # audit only — never isolate
            isolate = False
        elif mode == 3:        # dry run — show plan
            isolate = True
        else:
            isolate = ask_yes_no(
                "Move READ_ERROR files into _Problematic/ on the source volume?",
                default_yes=True)
            if not isolate and mode == 1:
                print("  (Files stay in place; recovery reads them directly.)\n")

    # -- recovery -----------------------------------------------------------
    recover = mode in (1, 3, 4)
    if not preflight(recover_wanted=recover):
        recover = ask_yes_no(
            "ddrescue is missing — continue WITHOUT recovery? "
            "(You can resume later from the report.)", default_yes=False)
        if not recover:
            print("Aborted — install ddrescue and re-run.")
            return

    # -- summary / confirm ---------------------------------------------------
    stage_names = {1: "audit → isolate → recover", 2: "audit only",
                   3: "dry run (audit + plan)", 4: "resume from report"}
    print("-" * 62)
    print(" Plan")
    print(f"   mode        : {stage_names[mode]}")
    print(f"   scan folder : {root}")
    if report_path:
        print(f"   report      : {report_path}")
    print(f"   extensions  : {ext if ext else '(all files)'}")
    print(f"   output to   : {out_dir}")
    print(f"   isolate     : {'yes' if isolate else 'no'}")
    print(f"   recover     : {'yes' if recover else 'no'}")
    print("-" * 62)
    if not ask_yes_no("Start?", default_yes=True):
        print("Aborted — nothing was done.")
        return

    run_pipeline(root=root, out_dir=out_dir, ext=ext,
                 dry_run=(mode == 3), isolate=isolate,
                 recover=recover, report=report_path)


# --------------------------------------------------------------------------
# Stage 1 — audit
# --------------------------------------------------------------------------

def audit_file(path):
    """Read a file in chunks. Returns a result dict. Never raises on I/O error."""
    total = 0
    start = time.monotonic()
    slow_chunks = 0
    error = None

    try:
        with open(path, "rb", buffering=0) as f:
            while True:
                t0 = time.monotonic()
                data = f.read(CHUNK)
                elapsed = time.monotonic() - t0
                if not data:
                    break
                total += len(data)
                if elapsed > SLOW_THRESHOLD:
                    slow_chunks += 1
    except OSError as e:
        error = f"{type(e).__name__}: {e}"

    elapsed = time.monotonic() - start
    speed = (total / (1024 * 1024)) / elapsed if elapsed else 0.0

    if error:
        status = "READ_ERROR"
    elif slow_chunks:
        status = "SLOW"
    else:
        status = "OK"

    return {
        "file": str(path),
        "status": status,
        "bytes_read": total,
        "seconds": round(elapsed, 3),
        "average_mib_s": round(speed, 2),
        "slow_chunks": slow_chunks,
        "error": error,
    }


def collect_files(root, extensions):
    """List candidate files under root, excluding _Problematic/_Slow dirs."""
    files = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in EXCLUDE_DIRS]
        for name in sorted(filenames):
            p = Path(dirpath) / name
            if extensions and p.suffix.lower().lstrip(".") not in extensions:
                continue
            files.append(p)
    files.sort()
    return files


def run_audit(root, extensions, report_path):
    files = collect_files(root, extensions)
    print(f"Found {len(files)} files to audit.")
    print(f"Report: {report_path}")
    print("Starting sequential read audit. Press Ctrl+C to stop safely.\n")

    if report_path.exists():
        sys.exit(f"STOP: Report already exists: {report_path}\n"
                 "Rename or preserve it before starting another audit.")

    completed = 0
    statuses = {"OK": 0, "SLOW": 0, "READ_ERROR": 0}
    bar = ProgressBar("Auditing", len(files))

    try:
        with report_path.open("x", encoding="utf-8") as report:
            for path in files:
                result = audit_file(path)
                report.write(json.dumps(result) + "\n")
                report.flush()
                completed += 1
                statuses[result["status"]] += 1
                bar.update(completed)

                if result["status"] != "OK":
                    bar.finish()  # clear the bar line before printing
                    print(f"[{completed}/{len(files)}] {result['status']}: "
                          f"{result['file']} ({result['average_mib_s']} MiB/s)")

    except KeyboardInterrupt:
        bar.finish()
        warn("Audit interrupted by user. Completed results are saved.")

    bar.finish(note=f"{completed}/{len(files)} files audited")
    print(f"  OK: {statuses['OK']}  SLOW: {statuses['SLOW']}  "
          f"READ_ERROR: {statuses['READ_ERROR']}")
    print(f"Report saved to: {report_path}\n")
    return [json.loads(line) for line in report_path.open(encoding="utf-8")
            if line.strip()]


# --------------------------------------------------------------------------
# Stage 2 — isolate
# --------------------------------------------------------------------------

def isolate_errors(root, error_records, dry_run):
    """Move READ_ERROR files into <root>/_Problematic/<original rel path>/."""
    if not error_records:
        print("No READ_ERROR files — nothing to isolate.\n")
        return []

    print(f"--- ISOLATE: {len(error_records)} files "
          f"({'dry-run' if dry_run else 'moving'}) ---")
    isolated = []
    bar = ProgressBar("Isolating", len(error_records))

    for rec in error_records:
        src = Path(rec["file"]).expanduser()
        if not src.exists():
            src = src.resolve()
        if not src.exists():
            print(f"  SKIP (missing): {src}")
            bar.done += 1
            bar.update()
            continue
        try:
            rel = src.resolve().relative_to(root)
        except ValueError:
            print(f"  SKIP (outside root): {src}")
            bar.done += 1
            bar.update()
            continue
        dst = root / "_Problematic" / rel

        if dry_run:
            print(f"  WOULD MOVE: {src} -> {dst}")
            isolated.append(src)
            bar.done += 1
            bar.update()
            continue

        try:
            dst.parent.mkdir(parents=True, exist_ok=True)
            if dst.exists():
                bar.finish()
                print(f"  SKIP (destination exists): {dst}")
                bar.done += 1
                bar.update()
                continue
            shutil.move(str(src), str(dst))
            isolated.append(dst)
        except OSError as e:
            bar.finish()
            print(f"  FAILED to move {src}: {e}")
        bar.done += 1
        bar.update()

    bar.finish(note=f"{len(isolated)} files isolated")
    print()
    return isolated


# --------------------------------------------------------------------------
# Stage 3 — recover
# --------------------------------------------------------------------------

def extract_previews(recovered_path, out_dir):
    """Extract embedded JPEG preview + thumbnail via exiftool, if available."""
    if not have_binary("exiftool"):
        return
    stem = recovered_path.stem
    for tag, suffix in (("PreviewImage", "_preview_embedded.jpg"),
                        ("ThumbnailImage", "_thumbnail.jpg")):
        out = out_dir / f"{stem}{suffix}"
        if out.exists():
            continue
        try:
            r = subprocess.run(
                ["exiftool", "-b", f"-{tag}", str(recovered_path)],
                capture_output=True, timeout=60)
            data = r.stdout
            if r.returncode == 0 and data.startswith(b"\xff\xd8"):  # JPEG magic
                out.write_bytes(data)
                print(f"    extracted: {out.name}")
        except (subprocess.SubprocessError, OSError):
            pass


def run_recovery(isolated, root, out_dir):
    if not isolated:
        print("No files to recover.\n")
        return

    if not have_binary("ddrescue"):
        warn("ddrescue not found on PATH. Install it (`brew install ddrescue`)"
             " or re-run later — isolated files are preserved.")
        return

    recovered_dir = out_dir / "Recovered"
    maps_dir = out_dir / "Maps"
    logs_dir = out_dir / "Logs"
    for d in (recovered_dir, maps_dir, logs_dir):
        d.mkdir(parents=True, exist_ok=True)

    print(f"--- RECOVER: {len(isolated)} files sequentially "
          f"(first pass only, no retries) ---\n")

    summary = []
    for idx, src in enumerate(isolated, start=1):
        try:
            rel = src.relative_to(root / "_Problematic")
        except ValueError:
            rel = Path(src.name)
        dst_dir = recovered_dir / rel.parent
        dst = dst_dir / src.name
        map_path = maps_dir / f"{src.name}.map"
        log_path = logs_dir / f"{src.name}.log"

        print(f"[{idx}/{len(isolated)}] === {src.name} "
              f"({fmt_bytes(src.stat().st_size)}) ===")

        if dst.exists() or map_path.exists():
            print("  SKIP: output or map already exists (resumable).")
            summary.append((src.name, "SKIPPED", None))
            continue

        dst_dir.mkdir(parents=True, exist_ok=True)
        cmd = ["ddrescue", "-n", "-v", str(src), str(dst), str(map_path)]
        try:
            with log_path.open("w", encoding="utf-8") as log:
                proc = subprocess.Popen(cmd, stdout=log, stderr=subprocess.STDOUT)
                # Byte-level progress: poll the growing mapfile while ddrescue runs.
                src_size = src.stat().st_size
                bar = ProgressBar(f"Rescuing {src.name}", src_size, unit="bytes")
                while proc.poll() is None:
                    try:
                        rec_bytes, _, _ = parse_mapfile(map_path)
                        bar.done = rec_bytes
                        bar.update()
                    except (OSError, ValueError):
                        pass  # mapfile not written yet
                    time.sleep(1.0)
                bar.done = parse_mapfile(map_path)[0] if map_path.exists() else 0
                bar.update()
                bar.finish(note="done" if proc.returncode == 0 else "failed")
            status = "OK" if proc.returncode == 0 else f"EXIT {proc.returncode}"
        except (subprocess.SubprocessError, OSError) as e:
            status = f"FAILED: {e}"

        if map_path.exists():
            rec_bytes, bad_bytes, bad_regions = parse_mapfile(map_path)
            src_size = src.stat().st_size
            pct = 100.0 * rec_bytes / src_size if src_size else 0.0
            print(f"  {status}: recovered {pct:.2f}% "
                  f"({fmt_bytes(rec_bytes)}, unreadable {fmt_bytes(bad_bytes)})")
            for pos, size, st in bad_regions:
                print(f"    bad region: offset 0x{pos:X} size {size} [{st}]")
            summary.append((src.name, status, pct))
            if status == "OK":
                extract_previews(dst, dst_dir)
        else:
            print(f"  {status}: no mapfile produced.")
            summary.append((src.name, status, None))
        print()

    print("--- RECOVERY SUMMARY ---")
    for name, status, pct in summary:
        pct_s = f"{pct:.2f}% recovered" if pct is not None else ""
        print(f"  {name}: {status} {pct_s}")
    print(f"\nRecovered files: {recovered_dir}")
    print(f"Mapfiles:        {maps_dir}")
    print(f"Logs:            {logs_dir}\n")


# --------------------------------------------------------------------------
# pipeline
# --------------------------------------------------------------------------

def load_report(report_path):
    records = [json.loads(line)
               for line in report_path.open(encoding="utf-8") if line.strip()]
    print(f"Loaded {len(records)} records from {report_path}\n")
    return records


def run_pipeline(root, out_dir, ext="", dry_run=False, isolate=True,
                 recover=True, report=None):
    root = Path(root).expanduser().resolve()
    out_dir = Path(out_dir).expanduser().resolve()

    if not root.is_dir():
        sys.exit(f"STOP: root directory not found: {root}")
    if str(root).startswith("/Volumes/") and not os.access(root, os.R_OK):
        sys.exit(f"STOP: cannot read {root} (not mounted or no permission)")

    extensions = {e.strip().lower() for e in ext.split(",") if e.strip()}

    print(f"diskrescue — root: {root}")
    print(f"output: {out_dir}  ext: {sorted(extensions) or 'all'}"
          f"  dry-run: {dry_run}\n")

    out_dir.mkdir(parents=True, exist_ok=True)

    # Stage 1 — audit (or load existing report)
    if report:
        report_path = Path(report).expanduser().resolve()
        if not report_path.is_file():
            sys.exit(f"STOP: report not found: {report_path}")
        records = load_report(report_path)
    else:
        stamp = time.strftime("%Y%m%d_%H%M%S")
        name = f"diskrescue_audit_{stamp}.jsonl"
        if extensions:
            name = f"diskrescue_audit_{'_'.join(sorted(extensions))}_{stamp}.jsonl"
        report_path = out_dir / name
        records = run_audit(root, extensions, report_path)

    error_records = [r for r in records if r["status"] == "READ_ERROR"]

    # Stage 2 — isolate
    if not isolate:
        print("Isolation disabled — files stay in place.\n")
        isolated = [Path(r["file"]) for r in error_records]
    else:
        isolated = isolate_errors(root, error_records, dry_run)

    # Stage 3 — recover
    if not recover:
        print("Recovery disabled — done after audit.\n")
    elif dry_run:
        print(f"--- RECOVER (dry-run): would run for {len(isolated)} files ---")
        for src in isolated:
            print(f"  ddrescue -n -v {src} -> {out_dir}/Recovered/...")
        print()
    else:
        run_recovery(isolated, root, out_dir)

    print("Done.")


# --------------------------------------------------------------------------
# main
# --------------------------------------------------------------------------

def main():
    # No arguments at all -> interactive wizard
    if len(sys.argv) == 1 and sys.stdin.isatty():
        interactive_mode()
        return

    ap = argparse.ArgumentParser(
        prog="diskrescue",
        description="Audit a volume for unreadable files, isolate them, "
                    "and recover them with ddrescue. Run with no arguments "
                    "for an interactive wizard.")
    ap.add_argument("root", nargs="?", default=None,
                    help="Root directory to scan (e.g. /Volumes/.../DCIM)")
    ap.add_argument("--output", default="~/Desktop/diskrescue",
                    help="Output directory (default: ~/Desktop/diskrescue)")
    ap.add_argument("--ext", default="",
                    help="Comma-separated extensions to scan (default: all files)")
    ap.add_argument("--dry-run", action="store_true",
                    help="Audit, but only print the isolate/recover plan")
    ap.add_argument("--no-isolate", action="store_true",
                    help="Do not move READ_ERROR files into _Problematic")
    ap.add_argument("--no-recover", action="store_true",
                    help="Skip the ddrescue recovery stage")
    ap.add_argument("--report", default="",
                    help="Use an existing JSONL report instead of auditing")
    args = ap.parse_args()

    if not args.root:
        if not sys.stdin.isatty():
            ap.error("no scan folder given and stdin is not a terminal "
                     "(interactive mode unavailable)")
        interactive_mode()
        return

    if not preflight(recover_wanted=not args.no_recover):
        sys.exit("STOP: install the missing tools above and re-run "
                 "(or pass --no-recover).")

    run_pipeline(root=args.root, out_dir=args.output, ext=args.ext,
                 dry_run=args.dry_run, isolate=not args.no_isolate,
                 recover=not args.no_recover,
                 report=args.report or None)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        warn("Interrupted. Any completed audit lines, mapfiles and partial "
             "clones are preserved.")
        sys.exit(130)
