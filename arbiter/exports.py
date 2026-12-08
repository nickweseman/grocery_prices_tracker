"""Walmart export pickup (Phase 5): the web app watches the downloads folder for the bookmarklet's
`Walmart-List-*.tsv` and adds it to today's run that is waiting for Walmart.

A file is used when it was saved after the waiting run started. While a run is in progress the
file waits until it finishes. A later export for a run that already got one is not used; the run
log notes it so the review page can say so. Files saved while the app was not running are picked
up when it starts (the first check runs at once).
"""
from __future__ import annotations

import os
import threading
import time
import traceback
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from sqlalchemy.orm import Session

from arbiter.attach import (
    ATTACHED, FAILED, IGNORED, AttachError, attach_walmart, export_events, is_waiting, log_path, runs_started_on,
)
from arbiter.config import Settings, load_settings
from arbiter.notify import Notifier, review_ready_text, review_url, toast
from arbiter.runlog import RunLog

EXPORT_GLOB = "Walmart-List-*.tsv"
POLL_SEC = 5.0
SETTLE_SEC = 2.0  # a file still being written gets another look on the next check
FOLDERID_DOWNLOADS = "374DE290-123F-4565-9164-39C4925E467B"


def downloads_folder() -> Path:
    """The user's Downloads folder (Windows knows it even when it has been moved)."""
    if os.name == "nt":
        try:
            import ctypes
            import uuid
            from ctypes import wintypes

            class GUID(ctypes.Structure):
                _fields_ = [("Data1", wintypes.DWORD), ("Data2", wintypes.WORD), ("Data3", wintypes.WORD),
                            ("Data4", ctypes.c_ubyte * 8)]

            guid = GUID.from_buffer_copy(uuid.UUID(FOLDERID_DOWNLOADS).bytes_le)
            out = ctypes.c_wchar_p()
            if ctypes.windll.shell32.SHGetKnownFolderPath(ctypes.byref(guid), 0, None, ctypes.byref(out)) == 0:
                try:
                    return Path(out.value)
                finally:
                    ctypes.windll.ole32.CoTaskMemFree(out)
        except Exception:
            pass
    return Path.home() / "Downloads"


def export_folder(settings: Settings) -> Path:
    d = settings.walmart.export_dir
    return Path(os.path.expandvars(os.path.expanduser(d))) if d else downloads_folder()


def _utc(ts: float) -> datetime:
    return datetime.fromtimestamp(ts, timezone.utc).replace(tzinfo=None)


class ExportWatcher:
    def __init__(self, session_factory: Callable[[], Session], config_path: Path, data_dir: Path,
                 notify: Notifier | None = toast, interval: float = POLL_SEC, settle: float = SETTLE_SEC):
        self.session_factory = session_factory
        self.config_path = Path(config_path)
        self.data_dir = Path(data_dir)
        self.notify = notify
        self.interval = interval
        self.settle = settle
        self.handled: dict[str, float] = {}  # file -> modification time already dealt with
        self.folder: Path | None = None
        self.problem: str | None = None
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    # ---- one check ----------------------------------------------------------------
    def poll_once(self, now: float | None = None) -> list[str]:
        """Check the folder once. Returns what happened, one line per file (for logs and tests)."""
        from arbiter.review import current_run

        settings = load_settings(self.config_path)
        self.folder = folder = export_folder(settings)
        if not folder.is_dir():
            self.problem = f"the Walmart export folder {folder} does not exist (walmart.export_dir in config.yaml)"
            return []
        self.problem = None
        now = time.time() if now is None else now
        new: list[tuple[float, Path]] = []
        for p in folder.glob(EXPORT_GLOB):
            try:
                mtime = p.stat().st_mtime
            except OSError:
                continue
            if self.handled.get(str(p)) == mtime or now - mtime < self.settle:
                continue
            new.append((mtime, p))
        if not new:
            return []
        out: list[str] = []
        with self.session_factory() as s:
            if current_run(s) is not None:
                return []  # a run is in progress: check again once it has finished
            for mtime, p in sorted(new):
                self.handled[str(p)] = mtime
                out.append(self._handle(s, settings, p, _utc(mtime)))
        return [m for m in out if m]

    def _handle(self, s: Session, settings: Settings, path: Path, saved_at: datetime) -> str:
        today = runs_started_on(s)
        target = next((r for r in today if is_waiting(s, r)), None)
        if target is not None and saved_at > target.started_at:
            try:
                text = path.read_text(encoding="utf-8-sig")
            except (OSError, UnicodeDecodeError) as e:
                return self._failed(target.id, path, f"could not read the file: {e}")
            try:
                res = attach_walmart(s, settings, target.id, text, path.name, self.data_dir)
            except AttachError as e:
                s.rollback()
                return self._failed(target.id, path, str(e))
            if self.notify:
                self.notify(*review_ready_text(res.strong_buys, res.buys), review_url(settings))
            return f"{path.name}: added to run {target.id}"
        # Not for a waiting run. A later export for a run that already got its export is noted.
        for r in today:
            if saved_at <= r.started_at:
                continue
            events = export_events(self.data_dir, r.id)
            if any(e["event"] == ATTACHED for e in events) and path.name not in {e.get("file") for e in events}:
                RunLog(log_path(self.data_dir, r.id)).event(IGNORED, file=path.name)
                return f"{path.name}: not used, run {r.id} already has its Walmart export"
            break
        return ""

    def _failed(self, run_id: int, path: Path, error: str) -> str:
        RunLog(log_path(self.data_dir, run_id)).event(FAILED, file=path.name, error=error[:300])
        return f"{path.name}: not used: {error}"

    # ---- background thread -------------------------------------------------------
    def _loop(self) -> None:
        log = self.data_dir / "logs" / "export-watcher.log"
        while True:
            try:
                for line in self.poll_once():
                    self._write(log, line)
            except Exception as e:  # keep watching; say why on the review page and in the log
                self.problem = f"the Walmart export check failed: {type(e).__name__}: {e}"[:300]
                self._write(log, traceback.format_exc())
            if self._stop.wait(self.interval):
                return

    @staticmethod
    def _write(log: Path, line: str) -> None:
        try:
            log.parent.mkdir(parents=True, exist_ok=True)
            with open(log, "a", encoding="utf-8") as f:
                f.write(f"{datetime.now():%Y-%m-%d %H:%M:%S} {line}\n")
        except OSError:
            pass

    def start(self) -> None:
        if self._thread is None:
            self._thread = threading.Thread(target=self._loop, name="walmart-export-watcher", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
