"""Database backups (SQLite online backup API), pruning, nightly scheduler and full export."""

import logging
import os
import re
import sqlite3
import tempfile
import threading
import zipfile
from dataclasses import dataclass
from datetime import datetime, time, timedelta, timezone
from pathlib import Path
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from app.config import DB_FILENAME

log = logging.getLogger(__name__)

BACKUP_PATTERN = re.compile(r"^rechnungstool-\d{8}-\d{6}\.sqlite3$")
BACKUP_HOUR = 3
KEEP_DEFAULT = 14
MAX_WAIT_SECONDS = 3600  # re-check the clock at least hourly (clock jumps, suspend)


def _copy_database(db_path: Path, target: Path) -> None:
    """Consistent copy of a (possibly live, WAL) database; both connections are closed."""
    src = sqlite3.connect(f"file:{Path(db_path).as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        dst = sqlite3.connect(target)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()


def backup_database(db_path: Path, backup_dir: Path, now: datetime) -> Path:
    """Write `backup_dir/rechnungstool-YYYYMMDD-HHMMSS.sqlite3`; never leaves a partial file."""
    backup_dir.mkdir(parents=True, exist_ok=True)
    final = backup_dir / f"rechnungstool-{now:%Y%m%d-%H%M%S}.sqlite3"
    fd, temp_name = tempfile.mkstemp(prefix=".backup-", suffix=".tmp", dir=backup_dir)
    os.close(fd)
    temp = Path(temp_name)
    try:
        _copy_database(db_path, temp)
        os.replace(temp, final)
    except BaseException:
        temp.unlink(missing_ok=True)
        raise
    return final


def _backup_files(backup_dir: Path) -> list[Path]:
    if not backup_dir.is_dir():
        return []
    return sorted(p for p in backup_dir.iterdir() if p.is_file() and BACKUP_PATTERN.match(p.name))


def prune_backups(backup_dir: Path, keep: int = KEEP_DEFAULT) -> list[Path]:
    """Delete the oldest backups beyond `keep`; only files matching the backup name pattern."""
    files = _backup_files(backup_dir)  # the timestamp in the name sorts chronologically
    doomed = files[: max(len(files) - keep, 0)]
    deleted = []
    for path in doomed:
        try:
            path.unlink()
            deleted.append(path)
        except OSError:
            log.exception("Altes Backup konnte nicht gelöscht werden: %s", path.name)
    return deleted


@dataclass(frozen=True)
class BackupInfo:
    name: str
    size: int
    modified: datetime


def list_backups(backup_dir: Path) -> list[BackupInfo]:
    """Existing backups, newest first."""
    items = []
    for path in reversed(_backup_files(backup_dir)):
        stat = path.stat()
        items.append(BackupInfo(path.name, stat.st_size, datetime.fromtimestamp(stat.st_mtime)))
    return items


def next_run_at(now: datetime, tz: str) -> datetime:
    """The next 03:00 local time strictly after `now` (tz-aware result in zone `tz`)."""
    try:
        zone = ZoneInfo(tz)
    except (ZoneInfoNotFoundError, ValueError):
        zone = datetime.now().astimezone().tzinfo or timezone.utc
    local = now.astimezone(zone)
    day = local.date()
    for _ in range(3):
        candidate = datetime.combine(day, time(BACKUP_HOUR), tzinfo=zone)
        # normalise through UTC so a nonexistent local time (DST gap) lands on a real instant
        candidate = candidate.astimezone(timezone.utc).astimezone(zone)
        if candidate > now:
            return candidate
        day += timedelta(days=1)
    raise RuntimeError("next_run_at: no candidate found")  # pragma: no cover


class BackupScheduler:
    """Daemon thread: a backup every night at 03:00 local time, then prune to 14."""

    def __init__(self, db_path: Path, backup_dir: Path, tz: str, keep: int = KEEP_DEFAULT):
        self.db_path = db_path
        self.backup_dir = backup_dir
        self.tz = tz
        self.keep = keep
        self._stop = threading.Event()
        self._thread = threading.Thread(target=self._loop, name="backup-scheduler", daemon=True)

    def start(self) -> None:
        self._thread.start()

    def stop(self) -> None:
        self._stop.set()
        if self._thread.is_alive():
            self._thread.join(timeout=10)

    def run_once(self, now: datetime) -> None:
        """One backup + prune. Errors are logged, never raised."""
        try:
            backup_database(self.db_path, self.backup_dir, now)
            prune_backups(self.backup_dir, self.keep)
        except Exception:
            log.exception("Datensicherung fehlgeschlagen")

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                due = next_run_at(datetime.now().astimezone(), self.tz)
                remaining = (due - datetime.now().astimezone()).total_seconds()
                if self._stop.wait(max(0.0, min(remaining, MAX_WAIT_SECONDS))):
                    return
                if datetime.now().astimezone() >= due:
                    self.run_once(due.replace(tzinfo=None))
            except Exception:  # never let the thread die
                log.exception("Backup-Planer: unerwarteter Fehler")
                if self._stop.wait(60):
                    return


def export_zip(db_path: Path, data_dir: Path) -> Path:
    """Temporary ZIP: fresh DB copy, `uploads/`, `invoices/` (with `assets/`). Caller deletes it."""
    fd, zip_name = tempfile.mkstemp(prefix="rechnungstool-export-", suffix=".zip")
    os.close(fd)
    zip_path = Path(zip_name)
    try:
        with tempfile.TemporaryDirectory() as tmp:
            db_copy = Path(tmp) / DB_FILENAME
            _copy_database(db_path, db_copy)
            with zipfile.ZipFile(zip_path, "w", zipfile.ZIP_DEFLATED) as z:
                z.write(db_copy, DB_FILENAME)
                for folder in ("uploads", "invoices"):
                    root = data_dir / folder
                    if not root.is_dir():
                        continue
                    for path in sorted(root.rglob("*")):
                        if path.is_file():
                            z.write(path, path.relative_to(data_dir).as_posix())
    except BaseException:
        zip_path.unlink(missing_ok=True)
        raise
    return zip_path
