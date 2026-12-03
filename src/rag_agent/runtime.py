"""Runtime locations must not default to the source checkout."""
import os
from pathlib import Path


def runtime_directory() -> Path:
    base = Path(os.environ.get("LOCALAPPDATA") or Path.home() / ".local" / "share")
    return base / "DocFlow"


def default_database() -> Path:
    return runtime_directory() / "platform.sqlite3"
