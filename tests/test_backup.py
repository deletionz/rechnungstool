import io
import sqlite3
import zipfile
from datetime import datetime
from pathlib import Path
from zoneinfo import ZoneInfo

import pytest

from app.backup import (
    BackupScheduler,
    backup_database,
    export_zip,
    list_backups,
    next_run_at,
    prune_backups,
)
from app.config import DB_FILENAME

BERLIN = ZoneInfo("Europe/Berlin")
UTC = ZoneInfo("UTC")
NOW = datetime(2026, 12, 17, 3, 0, 5)


def _make_db(path: Path) -> Path:
    con = sqlite3.connect(path)
    try:
        con.execute("PRAGMA journal_mode=WAL")
        con.execute("CREATE TABLE note (id INTEGER PRIMARY KEY, text TEXT)")
        con.execute("INSERT INTO note (text) VALUES ('Muster 3D-Druck')")
        con.commit()
    finally:
        con.close()
    return path


def test_backup_is_consistent_copy(tmp_path):
    src = _make_db(tmp_path / "live.sqlite3")
    out = backup_database(src, tmp_path / "backups", NOW)
    assert out.name == "rechnungstool-20261217-030005.sqlite3"
    con = sqlite3.connect(out)
    try:
        assert con.execute("SELECT text FROM note").fetchall() == [("Muster 3D-Druck",)]
        assert con.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    finally:
        con.close()
    assert [p.name for p in (tmp_path / "backups").iterdir()] == [out.name]  # no temp leftovers


def test_backup_failure_leaves_no_file(tmp_path):
    with pytest.raises(Exception):
        backup_database(tmp_path / "missing.sqlite3", tmp_path / "backups", NOW)
    assert list((tmp_path / "backups").iterdir()) == []


def test_prune_keeps_14(tmp_path):
    names = [f"rechnungstool-202612{d:02d}-030000.sqlite3" for d in range(1, 21)]  # 20 files
    for n in names:
        (tmp_path / n).write_bytes(b"x")
    other = tmp_path / "notizen.txt"
    other.write_text("bleibt")
    almost = tmp_path / "rechnungstool-20261201-030000.sqlite3.bak"
    almost.write_text("bleibt")
    deleted = prune_backups(tmp_path)
    assert sorted(p.name for p in deleted) == names[:6]
    left = sorted(p.name for p in tmp_path.iterdir() if p.name.endswith(".sqlite3"))
    assert left == names[6:]
    assert other.exists() and almost.exists()


def test_list_backups_newest_first(tmp_path):
    for n in ("rechnungstool-20261201-030000.sqlite3", "rechnungstool-20261202-030000.sqlite3"):
        (tmp_path / n).write_bytes(b"abc")
    (tmp_path / "x.txt").write_text("nein")
    items = list_backups(tmp_path)
    assert [i.name for i in items] == [
        "rechnungstool-20261202-030000.sqlite3", "rechnungstool-20261201-030000.sqlite3",
    ]
    assert items[0].size == 3
    assert list_backups(tmp_path / "gibtsnicht") == []


def test_export_zip_contains_db_and_pdfs(tmp_path):
    data = tmp_path / "data"
    (data / "uploads").mkdir(parents=True)
    (data / "invoices" / "assets").mkdir(parents=True)
    (data / "cache" / "thumbnails").mkdir(parents=True)
    (data / "backups").mkdir()
    _make_db(data / DB_FILENAME)
    (data / "uploads" / "logo.png").write_bytes(b"png")
    (data / "invoices" / "2026-001.pdf").write_bytes(b"%PDF")
    (data / "invoices" / "assets" / "logo.png").write_bytes(b"asset")
    (data / "cache" / "thumbnails" / "1.png").write_bytes(b"thumb")
    (data / "backups" / "rechnungstool-20261201-030000.sqlite3").write_bytes(b"old")

    out = export_zip(data / DB_FILENAME, data)
    try:
        with zipfile.ZipFile(out) as z:
            names = set(z.namelist())
            assert names == {
                DB_FILENAME, "uploads/logo.png", "invoices/2026-001.pdf", "invoices/assets/logo.png",
            }
            db_copy = tmp_path / "copy.sqlite3"
            db_copy.write_bytes(z.read(DB_FILENAME))
    finally:
        out.unlink()
    con = sqlite3.connect(db_copy)
    try:
        assert con.execute("SELECT count(*) FROM note").fetchone() == (1,)
    finally:
        con.close()


def test_export_route_requires_login_and_streams_zip(auth_client, client):
    data = auth_client.app.state.config.data_dir
    (data / "invoices").mkdir(exist_ok=True)
    (data / "invoices" / "2026-001.pdf").write_bytes(b"%PDF")
    r = auth_client.get("/backup/export")
    assert r.status_code == 200
    assert r.headers["content-type"] == "application/zip"
    assert 'filename="rechnungstool-export-' in r.headers["content-disposition"]
    with zipfile.ZipFile(io.BytesIO(r.content)) as z:
        assert DB_FILENAME in z.namelist()
        assert "invoices/2026-001.pdf" in z.namelist()


def test_export_route_without_login_redirects(auth_client):
    client = auth_client
    client.cookies.clear()
    r = client.get("/backup/export", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/login"


def test_settings_lists_backups(auth_client):
    data = auth_client.app.state.config.data_dir
    (data / "backups").mkdir(exist_ok=True)
    (data / "backups" / "rechnungstool-20261201-030000.sqlite3").write_bytes(b"x" * 2048)
    html = auth_client.get("/einstellungen").text
    assert "Datensicherung" in html
    assert "/backup/export" in html
    assert "rechnungstool-20261201-030000.sqlite3" in html


# ---- scheduler ---------------------------------------------------------------------------


def test_next_run_before_and_after_three():
    before = datetime(2026, 12, 17, 2, 0, tzinfo=BERLIN)
    assert next_run_at(before, "Europe/Berlin") == datetime(2026, 12, 17, 3, 0, tzinfo=BERLIN)
    after = datetime(2026, 12, 17, 3, 0, tzinfo=BERLIN)  # exactly 03:00 -> tomorrow
    assert next_run_at(after, "Europe/Berlin") == datetime(2026, 12, 18, 3, 0, tzinfo=BERLIN)
    late = datetime(2026, 12, 31, 23, 59, tzinfo=BERLIN)
    assert next_run_at(late, "Europe/Berlin") == datetime(2027, 1, 1, 3, 0, tzinfo=BERLIN)


def test_next_run_uses_zone_of_config_not_of_now():
    utc_now = datetime(2026, 12, 17, 1, 30, tzinfo=ZoneInfo("UTC"))  # 02:30 in Berlin
    assert next_run_at(utc_now, "Europe/Berlin") == datetime(2026, 12, 17, 3, 0, tzinfo=BERLIN)


def test_next_run_across_dst_change():
    # 29.03.2026: clocks go 02:00 -> 03:00; the day is 23 hours long.
    now = datetime(2026, 3, 28, 12, 0, tzinfo=BERLIN)
    nxt = next_run_at(now, "Europe/Berlin")
    assert (nxt.year, nxt.month, nxt.day, nxt.hour) == (2026, 3, 29, 3)
    assert nxt.utcoffset().total_seconds() == 2 * 3600  # CEST
    assert (nxt.astimezone(UTC) - now.astimezone(UTC)).total_seconds() == 14 * 3600
    # 25.10.2026: clocks go 03:00 -> 02:00; the day is 25 hours long.
    now = datetime(2026, 10, 24, 12, 0, tzinfo=BERLIN)
    nxt = next_run_at(now, "Europe/Berlin")
    assert (nxt.year, nxt.month, nxt.day, nxt.hour) == (2026, 10, 25, 3)
    assert nxt.utcoffset().total_seconds() == 3600  # CET
    assert (nxt.astimezone(UTC) - now.astimezone(UTC)).total_seconds() == 16 * 3600


def test_scheduler_run_once_logs_and_never_raises(tmp_path, caplog):
    sched = BackupScheduler(tmp_path / "missing.sqlite3", tmp_path / "backups", "Europe/Berlin")
    sched.run_once(NOW)  # must not raise
    assert "Datensicherung fehlgeschlagen" in caplog.text


def test_scheduler_run_once_backs_up_and_prunes(tmp_path):
    src = _make_db(tmp_path / "live.sqlite3")
    backups = tmp_path / "backups"
    backups.mkdir()
    for d in range(1, 15):
        (backups / f"rechnungstool-202611{d:02d}-030000.sqlite3").write_bytes(b"x")
    sched = BackupScheduler(src, backups, "Europe/Berlin")
    sched.run_once(NOW)
    files = sorted(p.name for p in backups.iterdir())
    assert len(files) == 14
    assert "rechnungstool-20261217-030005.sqlite3" in files
    assert "rechnungstool-20261101-030000.sqlite3" not in files


def test_scheduler_start_stop(tmp_path):
    sched = BackupScheduler(tmp_path / "x.sqlite3", tmp_path / "b", "Europe/Berlin")
    sched.start()
    assert sched._thread.is_alive() and sched._thread.daemon
    sched.stop()
    assert not sched._thread.is_alive()


def test_app_starts_scheduler_only_when_enabled(tmp_path):
    from fastapi.testclient import TestClient

    from app.config import Config
    from app.main import create_app

    with TestClient(create_app(Config(data_dir=tmp_path / "a"))) as c:
        assert c.app.state.scheduler is None
    with TestClient(create_app(Config(data_dir=tmp_path / "b", scheduler=True))) as c:
        sched = c.app.state.scheduler
        assert sched._thread.is_alive()
    assert not sched._thread.is_alive()


def test_config_from_env_disable_flag(monkeypatch):
    from app.config import Config

    monkeypatch.delenv("RECHNUNGSTOOL_DISABLE_SCHEDULER", raising=False)
    assert Config.from_env().scheduler is True
    monkeypatch.setenv("RECHNUNGSTOOL_DISABLE_SCHEDULER", "1")
    assert Config.from_env().scheduler is False
