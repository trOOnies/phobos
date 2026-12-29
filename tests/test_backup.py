"""The copy of the database of each day, written when Phobos closes."""

from __future__ import annotations

import logging
import sqlite3
from contextlib import closing
from datetime import date, timedelta

from fastapi.testclient import TestClient

from phobos import db
from phobos.web.app import create_app


def test_closing_copies_the_database(no_ffmpeg):
    folder = no_ffmpeg.data_dir / "backups"
    with TestClient(create_app(no_ffmpeg), headers={"X-Phobos": "1"}) as client:
        assert client.post("/api/albums", json={"name": "Seaside"}).is_success
        assert client.get("/api/info").json()["backups_dir"] == str(folder)
        assert not folder.exists()  # only on closing
    [copy] = folder.iterdir()  # one self-contained file
    assert copy.name == f"phobos-{date.today()}.db"
    with closing(sqlite3.connect(copy)) as conn:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert conn.execute("SELECT name FROM albums").fetchall() == [("Seaside",)]


def test_the_help_downloads_the_database(client, tmp_path):
    client.post("/api/albums", json={"name": "Seaside"})
    response = client.get("/api/backup")
    assert response.status_code == 200 and response.headers["cache-control"] == "no-store"
    assert f'filename="phobos-{date.today()}.db"' in response.headers["content-disposition"]
    (tmp_path / "copy.db").write_bytes(response.content)
    with closing(sqlite3.connect(tmp_path / "copy.db")) as conn:
        assert conn.execute("SELECT name FROM albums").fetchall() == [("Seaside",)]
    assert 'href="/api/backup"' in client.get("/").text


def test_only_the_latest_days_are_kept(tmp_path):
    database, folder = tmp_path / "phobos.db", tmp_path / "backups"
    db.init_db(database)
    folder.mkdir()
    (folder / "phobos-mine.db").write_text("not one of its own")
    for n in range(5):
        db.daily_backup(database, folder, date(2026, 1, 30) + timedelta(days=n), keep=3)
    assert sorted(f.name for f in folder.iterdir()) == [
        "phobos-2026-02-01.db",
        "phobos-2026-02-02.db",
        "phobos-2026-02-03.db",
        "phobos-mine.db",
    ]


def test_a_backup_that_fails_only_logs_it(no_ffmpeg, monkeypatch, caplog):
    def full(path, folder, day):
        raise OSError("No space left on device")

    monkeypatch.setattr(db, "daily_backup", full)
    with caplog.at_level(logging.ERROR), TestClient(create_app(no_ffmpeg)):
        pass
    assert "couldn't write today's backup" in caplog.text
