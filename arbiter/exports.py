"""Export pickup (Phase 5, Amazon added 2026-12-12): the web app watches the downloads folder for
the bookmarklets' `Walmart-List-*.tsv` and `Amazon-List-*.tsv`.

An export is added to today's run that is waiting for that store (it has the other store's
prices) when it was saved after that run started. With no such run, and no run today that already
has that store, the export starts today's run (only exports saved today do). While a run is in
progress the file waits until it finishes. A later export of a store for a run that already has
it is not used; the run log notes it so the review page can say so. Files saved while the app was
not running are picked up when it starts (the first check runs at once).
"""
from __future__ import annotations

import os
import threading
import time
import traceback
from datetime import date, datetime, timezone
from pathlib import Path
from typing import Callable

from sqlalchemy.orm import Session

from arbiter.attach import (
    AttachError, attach_export, export_events, export_store, failed_event, ignored_event, is_waiting, log_path,
    runs_started_on, start_export_run, stores_priced,
)
from arbiter.config import Settings, load_settings
from arbiter.notify import Notifier, review_ready_text, review_url, toast
from arbiter.runlog import RunLog

EXPORT_GLOBS = ("Walmart-List-*.tsv", "Amazon-List-*.tsv")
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
            self.problem = f"the export folder {folder} does not exist (walmart.export_dir in config.yaml)"
            return []
        self.problem = None
        now = time.time() if now is None else now
        new: list[tuple[float, Path]] = []
        for p in (p for g in EXPORT_GLOBS for p in folder.glob(g)):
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
        store = export_store(path.name)
        if store is None:
            return ""
        today = runs_started_on(s)
        if any(path.name == e.get("file") for r in today for e in export_events(self.data_dir, r.id)):
            return ""  # already used or noted (seen again after a restart)
        try:
            text = path.read_text(encoding="utf-8-sig")
        except (OSError, UnicodeDecodeError) as e:
            text, read_error = None, f"could not read the file: {e}"
        target = next((r for r in today if is_waiting(s, r, store) and saved_at > r.started_at), None)
        if target is not None:
            if text is None:
                return self._failed(target.id, store, path, read_error)
            try:
                res = attach_export(s, settings, target.id, store, text, path.name, self.data_dir)
            except AttachError as e:
                s.rollback()
                return self._failed(target.id, store, path, str(e))
            if self.notify:
                self.notify(*review_ready_text(res.strong_buys, res.buys), review_url(settings))
            return f"{path.name}: added to run {target.id}"
        # A later export of a store for a run that already has that store's prices is noted.
        has = next((r for r in today if saved_at > r.started_at and store in stores_priced(s, r.id)), None)
        if has is not None:
            RunLog(log_path(self.data_dir, has.id)).event(ignored_event(store), file=path.name)
            return f"{path.name}: not used, run {has.id} already has {store.title()} prices"
        # Otherwise today's first export starts today's run; files older than a run of today, or
        # left in the folder from another day, do not.
        if datetime.fromtimestamp(path.stat().st_mtime).date() != date.today() or text is None:
            return ""
        if any(r.started_at >= saved_at for r in today):
            return ""
        try:
            res = start_export_run(s, settings, store, text, path.name, self.data_dir)
        except AttachError as e:
            s.rollback()
            return f"{path.name}: not used: {e}"
        return f"{path.name}: started run {res.run_id}"

    def _failed(self, run_id: int, store: str, path: Path, error: str) -> str:
        RunLog(log_path(self.data_dir, run_id)).event(failed_event(store), file=path.name, error=error[:300])
        return f"{path.name}: not used: {error}"

    # ---- background thread -------------------------------------------------------
    def _loop(self) -> None:
        log = self.data_dir / "logs" / "export-watcher.log"
        while True:
            try:
                for line in self.poll_once():
                    self._write(log, line)
            except Exception as e:  # keep watching; say why on the review page and in the log
                self.problem = f"the export check failed: {type(e).__name__}: {e}"[:300]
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
            self._thread = threading.Thread(target=self._loop, name="export-watcher", daemon=True)
            self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread is not None:
            self._thread.join(timeout=10)
