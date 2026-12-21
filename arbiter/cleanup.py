"""Delete old debug files: data/debug/<run-id>/ folders, and the slot check's
data/debug/slots/<YYYYMMDD>/ folders, older than 14 days (see spec, Logging).

Only those folders are touched. Anything else there
(hand-made capture folders) and every other part of data/ (backups, uploads, the browser
profile) is left alone.
"""
from __future__ import annotations

import shutil
import time
from dataclasses import dataclass, field
from pathlib import Path

DEBUG_KEEP_DAYS = 14


@dataclass
class Cleanup:
    removed: list[Path] = field(default_factory=list)
    freed_bytes: int = 0
    failed: list[str] = field(default_factory=list)


def _newest_mtime(folder: Path) -> float:
    newest = folder.stat().st_mtime
    for p in folder.rglob("*"):
        try:
            newest = max(newest, p.stat().st_mtime)
        except OSError:
            pass
    return newest


def _size(folder: Path) -> int:
    total = 0
    for p in folder.rglob("*"):
        try:
            if p.is_file():
                total += p.stat().st_size
        except OSError:
            pass
    return total


def old_debug_folders(data_dir: Path, days: int = DEBUG_KEEP_DAYS, now: float | None = None) -> list[Path]:
    """Run-id folders under data/debug, and date folders under data/debug/slots, whose newest file
    is more than `days` old."""
    root = Path(data_dir) / "debug"
    if not root.is_dir():
        return []
    cutoff = (now if now is not None else time.time()) - days * 86400

    def old(folder: Path, name_ok) -> list[Path]:
        if not folder.is_dir():
            return []
        return sorted((p for p in folder.iterdir()
                       if p.is_dir() and not p.is_symlink() and name_ok(p.name) and _newest_mtime(p) < cutoff),
                      key=lambda p: int(p.name))

    return (
        old(root, str.isdigit)
        + old(root / "slots", lambda n: n.isdigit() and len(n) == 8)
        + old(root / "amazon-export", lambda n: n.isdigit() and len(n) == 8)
        + old(root / "walmart-export", lambda n: n.isdigit() and len(n) == 8)
    )


def clean_debug(data_dir: Path, days: int = DEBUG_KEEP_DAYS, now: float | None = None,
                dry_run: bool = False) -> Cleanup:
    """Delete run-id debug folders older than `days`. Never raises: a folder that cannot be
    deleted (a file open elsewhere) is reported and tried again next time."""
    out = Cleanup()
    for folder in old_debug_folders(data_dir, days, now):
        size = _size(folder)
        if not dry_run:
            try:
                shutil.rmtree(folder)
            except OSError as e:
                out.failed.append(f"{folder.name}: {e}")
                continue
        out.removed.append(folder)
        out.freed_bytes += size
    return out
