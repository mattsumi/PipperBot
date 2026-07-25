#!/usr/bin/env python3
"""One exe that starts PipperBot.exe and companion.exe together.

Both programs are carried inside this launcher. They are unpacked to a stable
folder (NOT the temp dir PyInstaller wipes on exit) so PipperBot keeps its
Neokyo login, settings and logs between runs. The launcher then waits for both
children, since a --onefile parent deletes its extraction dir the moment it
exits.

companion.exe is not in this repo. Drop your own next to launcher.py and
uncomment it below (and in the build command) to have it start alongside
PipperBot.

Build (run from this folder, after PipperBot.exe exists in dist/):
    python -m PyInstaller --onefile --noconsole --name PipperBotSuite ^
        --add-binary "dist/PipperBot.exe;." launcher.py
    # add for a second program:  --add-binary "companion.exe;."
"""

import os
import shutil
import subprocess
import sys
from pathlib import Path

PROGRAMS = (
    "PipperBot.exe",
    # "companion.exe",
)
INSTALL_DIR = Path(os.environ.get("LOCALAPPDATA", Path.home())) / "PipperBot"


def unpack(src_dir: Path) -> list:
    """Copy the bundled exes to the stable folder. Returns paths to run."""
    INSTALL_DIR.mkdir(parents=True, exist_ok=True)
    paths = []
    for name in PROGRAMS:
        src, dst = src_dir / name, INSTALL_DIR / name
        if not src.exists():
            continue
        # Skip the copy when unchanged, and when the file is locked by a
        # still-running previous instance — the existing copy is fine.
        if not dst.exists() or dst.stat().st_size != src.stat().st_size:
            try:
                shutil.copy2(src, dst)
            except OSError:
                if not dst.exists():
                    raise
        paths.append(dst)
    return paths


def main():
    src_dir = Path(getattr(sys, "_MEIPASS", Path(__file__).parent))
    procs = []
    for exe in unpack(src_dir):
        try:
            procs.append(subprocess.Popen([str(exe)], cwd=str(INSTALL_DIR)))
        except OSError as e:
            print(f"could not start {exe.name}: {e}", file=sys.stderr)
    for p in procs:  # keep this process alive so nothing is cleaned up early
        p.wait()


if __name__ == "__main__":
    main()
