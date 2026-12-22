"""Files copied from a source message (images) and their cleanup. No discord.py imports."""
from __future__ import annotations

import re
from pathlib import Path
from typing import Iterable

ALLOWED_EXTENSIONS = (".png", ".jpg", ".jpeg", ".gif", ".webp")
_NAME_RE = re.compile(r"^source-(\d+)-\d+\.[a-z0-9]+$")


def _extension(filename: str) -> str:
    suffix = Path(filename or "").suffix.lower()
    return suffix if suffix in ALLOWED_EXTENSIONS else ".png"


def save_source_files(directory: Path, campaign_id: int, files: Iterable[tuple[str, bytes]]) -> list[str]:
    """Write copied images as ``source-<campaign>-<n>.<ext>`` and return their paths."""
    directory.mkdir(parents=True, exist_ok=True)
    paths = []
    for index, (filename, data) in enumerate(files, start=1):
        path = directory / f"source-{campaign_id}-{index}{_extension(filename)}"
        path.write_bytes(data)
        paths.append(str(path))
    return paths


def remove_source_files(directory: Path, campaign_id: int) -> int:
    removed = 0
    for path in directory.glob(f"source-{campaign_id}-*"):
        if _NAME_RE.match(path.name):
            path.unlink(missing_ok=True)
            removed += 1
    return removed


def campaign_ids_with_files(directory: Path) -> set[int]:
    if not directory.is_dir():
        return set()
    ids = set()
    for path in directory.iterdir():
        match = _NAME_RE.match(path.name)
        if match:
            ids.add(int(match.group(1)))
    return ids
