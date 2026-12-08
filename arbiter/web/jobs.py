"""Browser work started from the web app runs as separate `arbiter` processes.

The price check, the Add-form fetch and `login` all use the one browser profile and take the
same run lock as the CLI, so the web app and the scheduled task never drive it at once.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import uuid
from dataclasses import dataclass
from pathlib import Path

from arbiter.config import PROJECT_ROOT


@dataclass
class FetchStatus:
    state: str  # running | done | failed
    result: dict | None = None
    error: str | None = None


def _tail(path: Path, n: int = 600) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")[-n:].strip()
    except OSError:
        return ""


class Launcher:
    def __init__(self, db_path: Path, config_path: Path, data_dir: Path):
        self.db_path = Path(db_path)
        self.config_path = Path(config_path)
        self.data_dir = Path(data_dir)
        self.run_proc: subprocess.Popen | None = None
        self.fetches: dict[str, subprocess.Popen] = {}

    def _spawn(self, args: list[str], out_name: str) -> subprocess.Popen:
        out = self.data_dir / "logs" / out_name
        out.parent.mkdir(parents=True, exist_ok=True)
        flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
        with open(out, "w", encoding="utf-8") as fh:
            return subprocess.Popen(
                [sys.executable, "-m", "arbiter.cli", *args],
                cwd=PROJECT_ROOT, stdout=fh, stderr=subprocess.STDOUT, stdin=subprocess.DEVNULL,
                creationflags=flags, env={**os.environ, "PYTHONIOENCODING": "utf-8"},
            )

    # ---- price check --------------------------------------------------------------
    def run_active(self) -> bool:
        return self.run_proc is not None and self.run_proc.poll() is None

    def start_run(self, store: str | None = None, walmart_file: Path | None = None) -> None:
        args = ["run", "--db", str(self.db_path), "--config", str(self.config_path)]
        if store:
            args += ["--store", store]
        if walmart_file is not None:
            args += ["--walmart-file", str(walmart_file)]
        self.run_proc = self._spawn(args, "web-run.out")

    def run_failure(self) -> str | None:
        """Why the last run started here exited with an error (exit code 1), if it did."""
        p = self.run_proc
        if p is None or p.poll() is None or p.returncode in (0, 2):
            return None
        return _tail(self.data_dir / "logs" / "web-run.out") or f"exit code {p.returncode}"

    # ---- cart step ----------------------------------------------------------------
    carts_proc: subprocess.Popen | None = None

    def carts_active(self) -> bool:
        return self.carts_proc is not None and self.carts_proc.poll() is None

    def start_carts(self, run_id: int) -> None:
        self.carts_proc = self._spawn(
            ["carts", "--run", str(run_id), "--db", str(self.db_path), "--config", str(self.config_path),
             "--data-dir", str(self.data_dir)],
            "web-carts.out")

    def carts_failure(self) -> str | None:
        """Why the last cart step started here ended with an error (exit code 1), if it did."""
        p = self.carts_proc
        if p is None or p.poll() is None or p.returncode in (0, 2):
            return None
        return _tail(self.data_dir / "logs" / "web-carts.out") or f"exit code {p.returncode}"

    def busy(self) -> bool:
        """A price check or cart step started here is using the browser profile."""
        return self.run_active() or self.carts_active()

    # ---- Add form fetch -----------------------------------------------------------
    def _fetch_out(self, job: str) -> Path:
        return self.data_dir / "fetch" / f"{job}.json"

    def start_fetch(self, asin: str, walmart_id: str) -> str:
        job = uuid.uuid4().hex[:12]
        out = self._fetch_out(job)
        out.parent.mkdir(parents=True, exist_ok=True)
        self.fetches[job] = self._spawn(
            ["fetch-item", "--amazon", asin, "--walmart", walmart_id, "--out", str(out),
             "--config", str(self.config_path)],
            f"web-fetch-{job}.out")
        return job

    def fetch_status(self, job: str) -> FetchStatus:
        p = self.fetches.get(job)
        if p is None:
            return FetchStatus("failed", error="unknown fetch; start again")
        out = self._fetch_out(job)
        if p.poll() is None:
            return FetchStatus("running")
        log = self.data_dir / "logs" / f"web-fetch-{job}.out"
        if p.returncode == 0 and out.exists():
            result = json.loads(out.read_text(encoding="utf-8"))
            out.unlink(missing_ok=True)
            log.unlink(missing_ok=True)
            self.fetches.pop(job, None)
            return FetchStatus("done", result=result)
        return FetchStatus("failed", error=_tail(log) or f"exit code {p.returncode}")

    # ---- login --------------------------------------------------------------------
    def start_login(self) -> None:
        self._spawn(["login", "--config", str(self.config_path)], "web-login.out")
