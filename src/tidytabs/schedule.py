"""Run `tidytabs tidy` every hour with a macOS launch agent."""

import os
import plistlib
import subprocess
import sys
from pathlib import Path
from typing import Callable

LABEL = "com.tidytabs.tidy"
AGENTS_DIR = Path.home() / "Library" / "LaunchAgents"
INTERVAL_SECONDS = 3600


def schedule_on(
    agents_dir: Path = AGENTS_DIR,
    log_dir: Path | None = None,
    python: str = sys.executable,
    browser: str = "brave",
    uid: int | None = None,
    run: Callable = subprocess.run,
) -> Path:
    """Write the launch agent and load it. Return the path of the agent file."""
    from tidytabs.native_host import default_socket_dir

    log_dir = log_dir or default_socket_dir()
    uid = os.getuid() if uid is None else uid
    agents_dir.mkdir(parents=True, exist_ok=True)
    log_dir.mkdir(parents=True, exist_ok=True)
    path = agents_dir / f"{LABEL}.plist"
    if path.exists():  # replace an older schedule
        run(["launchctl", "bootout", f"gui/{uid}/{LABEL}"], capture_output=True, text=True)
    log = str(log_dir / "tidy.log")
    path.write_bytes(plistlib.dumps({
        "Label": LABEL,
        "ProgramArguments": [python, "-m", "tidytabs.cli", "tidy", "--browser", browser],
        "StartInterval": INTERVAL_SECONDS,
        "StandardOutPath": log,
        "StandardErrorPath": log,
    }))
    result = run(["launchctl", "bootstrap", f"gui/{uid}", str(path)], capture_output=True, text=True)
    if result.returncode != 0:
        raise RuntimeError(f"launchctl could not load {path}: {result.stderr.strip()}")
    return path


def schedule_off(agents_dir: Path = AGENTS_DIR, uid: int | None = None, run: Callable = subprocess.run) -> bool:
    """Unload and remove the launch agent. Return False if no schedule was on."""
    uid = os.getuid() if uid is None else uid
    path = agents_dir / f"{LABEL}.plist"
    if not path.exists():
        return False
    run(["launchctl", "bootout", f"gui/{uid}/{LABEL}"], capture_output=True, text=True)
    path.unlink()
    return True
