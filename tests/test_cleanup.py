"""Debug-file cleanup: run folders under data/debug older than 14 days, nothing else."""
import os
import time

from arbiter.cleanup import clean_debug, old_debug_folders

DAY = 86400


def _folder(path, age_days, now):
    path.mkdir(parents=True)
    f = path / "page.html"
    f.write_text("x" * 100)
    t = now - age_days * DAY
    os.utime(f, (t, t))
    os.utime(path, (t, t))
    return path


def test_removes_only_old_run_folders(tmp_path):
    now = time.time()
    debug = tmp_path / "debug"
    old = _folder(debug / "3", 20, now)
    fresh = _folder(debug / "12", 2, now)
    named = _folder(debug / "capture", 30, now)          # not a run folder
    backups = _folder(tmp_path / "backups" / "7", 40, now)  # outside data/debug
    assert old_debug_folders(tmp_path, now=now) == [old]

    res = clean_debug(tmp_path, now=now, dry_run=True)
    assert res.removed == [old] and old.exists()

    res = clean_debug(tmp_path, now=now)
    assert res.removed == [old] and res.freed_bytes == 100
    assert not old.exists() and fresh.exists() and named.exists() and backups.exists()


def test_folder_with_a_recent_file_is_kept(tmp_path):
    now = time.time()
    run = _folder(tmp_path / "debug" / "5", 30, now)
    (run / "pages").mkdir()
    (run / "pages" / "new.html").write_text("y")  # written today (a retry into the same run)
    assert old_debug_folders(tmp_path, now=now) == []


def test_no_debug_folder(tmp_path):
    assert clean_debug(tmp_path).removed == []


def test_removes_old_slot_check_days(tmp_path):
    now = time.time()
    slots = tmp_path / "debug" / "slots"
    old = _folder(slots / "20261101", 20, now)
    fresh = _folder(slots / "20261210", 1, now)
    _folder(slots / "notes", 30, now)  # not a date folder
    assert old_debug_folders(tmp_path, now=now) == [old]
    clean_debug(tmp_path, now=now)
    assert not old.exists() and fresh.exists() and (slots / "notes").exists()


def test_removes_old_walmart_export_days(tmp_path):
    now = time.time()
    wm = tmp_path / "debug" / "walmart-export"
    old = _folder(wm / "20261101", 20, now)
    fresh = _folder(wm / "20261220", 1, now)
    assert old_debug_folders(tmp_path, now=now) == [old]
    clean_debug(tmp_path, now=now)
    assert not old.exists() and fresh.exists()
