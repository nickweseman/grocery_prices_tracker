"""A lock file so two runs (or a run and the cart step / login) never share the profile at once.

Uses an OS-level file lock, so a crashed process never leaves a stale lock behind.
"""
from __future__ import annotations

import os
from pathlib import Path

from arbiter.config import DATA_DIR

DEFAULT_LOCK = DATA_DIR / "run.lock"


class AlreadyRunning(RuntimeError):
    pass


class RunLock:
    def __init__(self, path: Path = DEFAULT_LOCK, what: str = "price check"):
        self.path = Path(path)
        self.what = what
        self._fh = None

    def __enter__(self):
        self.path.parent.mkdir(parents=True, exist_ok=True)
        fh = open(self.path, "a+")
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_NBLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except OSError:
            fh.close()
            raise AlreadyRunning("Another run is already using the browser profile; try again when it finishes.")
        self._fh = fh
        return self

    def __exit__(self, *exc):
        fh, self._fh = self._fh, None
        if fh is None:
            return
        try:
            if os.name == "nt":
                import msvcrt
                fh.seek(0)
                msvcrt.locking(fh.fileno(), msvcrt.LK_UNLCK, 1)
            else:
                import fcntl
                fcntl.flock(fh, fcntl.LOCK_UN)
        finally:
            fh.close()
