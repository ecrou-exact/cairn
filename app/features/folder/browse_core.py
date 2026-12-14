"""Browse one directory at a time on the machine running Cairn."""

from __future__ import annotations

import os
from contextlib import suppress
from pathlib import Path


class BrowseError(ValueError):
    pass


def list_folders(raw: str) -> dict:
    try:
        folder = Path(raw).expanduser() if raw else Path.home()
        if not folder.is_absolute() or (os.name == "nt" and len(folder.drive) != 2):
            raise BrowseError("Enter an absolute path on the Cairn machine, or start from Home.")
        folder = Path(os.path.abspath(folder))
        children = []
        with os.scandir(folder) as entries:
            for entry in entries:
                # An unavailable symlink must not hide the rest of the folder.
                with suppress(OSError):
                    if entry.is_dir():
                        children.append({"name": entry.name, "path": entry.path})
        drives = sorted(os.listdrives()) if os.name == "nt" else []
    except (OSError, RuntimeError, UnicodeError) as exc:
        raise BrowseError("Cairn could not open this folder.") from exc

    return {
        "path": str(folder),
        "parent": str(folder.parent) if folder.parent != folder else None,
        "folders": sorted(children, key=lambda child: (child["name"].casefold(), child["name"])),
        "drives": drives,
    }
