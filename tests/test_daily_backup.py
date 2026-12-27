"""The copies of the database kept for the last days, written when the app starts and closes."""

import datetime as dt
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from phobos import daily_backup
from phobos.config import Settings

LOCAL = "http://127.0.0.1"  # the app only answers to this computer's names
TODAY = dt.date(2026, 12, 27)


def add(database: Path, name: str) -> None:
    with closing(sqlite3.connect(database)) as conn, conn:
        conn.execute("CREATE TABLE IF NOT EXISTS things (name TEXT)")
        conn.execute("INSERT INTO things VALUES (?)", (name,))


def things(database: Path) -> list[str]:
    with closing(sqlite3.connect(database)) as conn:
        return [name for (name,) in conn.execute("SELECT name FROM things ORDER BY rowid")]


def files(folder: Path) -> list[str]:
    return sorted(path.name for path in folder.iterdir())


def tables(database: Path) -> set[str]:
    with closing(sqlite3.connect(database)) as conn:
        return {name for (name,) in conn.execute("SELECT name FROM sqlite_master")}


@pytest.fixture
def database(tmp_path: Path) -> Path:
    path = tmp_path / "library.db"
    add(path, "first")
    return path


def test_a_copy_of_the_day_is_replaced_by_a_later_one(database: Path):
    copy = daily_backup.daily_backup(database, TODAY)
    assert copy == database.parent / "backups" / "library-2026-12-27.db"
    assert things(copy) == ["first"]
    add(database, "second")
    assert daily_backup.daily_backup(database, TODAY) == copy
    assert things(copy) == ["first", "second"]
    assert files(copy.parent) == [copy.name]


def test_only_the_latest_copies_are_kept(database: Path):
    folder = database.parent / "backups"
    folder.mkdir()
    others = ["library-2020-01-01 mine.db", "library-before-x.db", "other-2020-01-01.db"]
    for name in others:
        (folder / name).write_bytes(b"")
    days = [TODAY - dt.timedelta(days=n) for n in range(15, -1, -1)]  # oldest first
    for day in days:
        daily_backup.daily_backup(database, day)
    kept = [f"library-{day.isoformat()}.db" for day in days[-14:]]
    assert files(folder) == sorted(kept + others)  # and nothing else is touched


def test_a_copy_of_a_database_in_use(database: Path):
    with closing(sqlite3.connect(database)) as conn:
        conn.execute("PRAGMA journal_mode = WAL")
        conn.execute("INSERT INTO things VALUES ('second')")
        conn.commit()  # only in the -wal file so far
        conn.execute("INSERT INTO things VALUES ('not saved yet')")
        copy = daily_backup.daily_backup(database, TODAY)
        conn.rollback()
    assert things(copy) == ["first", "second"]
    assert files(copy.parent) == [copy.name]  # a whole database on its own


def test_a_copy_cut_short_never_replaces_a_good_one(database: Path, monkeypatch):
    copy = daily_backup.daily_backup(database, TODAY)

    def disk_full(database: Path, dest: Path) -> None:
        dest.write_bytes(b"half a copy")
        raise sqlite3.OperationalError("database or disk is full")

    with monkeypatch.context() as patch:
        patch.setattr(daily_backup, "_copy", disk_full)
        with pytest.raises(sqlite3.OperationalError):
            daily_backup.daily_backup(database, TODAY)
    assert things(copy) == ["first"]
    assert files(copy.parent) == [copy.name]


def test_what_a_copy_cut_short_left_is_no_problem(database: Path):
    folder = database.parent / "backups"
    folder.mkdir()
    (folder / "library.db.partial").write_bytes(b"half a copy")
    (folder / "library.db.partial-journal").write_bytes(b"half a journal")
    copy = daily_backup.daily_backup(database, TODAY)
    assert things(copy) == ["first"]
    assert files(folder) == [copy.name]


def test_without_a_database_there_is_nothing_to_copy(tmp_path: Path):
    assert daily_backup.daily_backup(tmp_path / "library.db", TODAY) is None
    assert files(tmp_path) == []


def test_starting_only_writes_the_first_copy_of_the_day(database: Path):
    daily_backup.back_up_on_starting(database)
    (copy,) = (database.parent / "backups").iterdir()
    add(database, "second")
    daily_backup.back_up_on_starting(database)
    assert things(copy) == ["first"]
    daily_backup.back_up_on_closing(database)
    assert things(copy) == ["first", "second"]
    assert files(copy.parent) == [copy.name]


@pytest.mark.parametrize("when", ["starting", "closing"])
def test_a_failure_does_not_stop_the_app(database: Path, caplog, when: str):
    (database.parent / "backups").write_text("a file where the folder should be")
    getattr(daily_backup, f"back_up_on_{when}")(database)
    assert "Couldn't write today's copy" in caplog.text


def test_closing_the_app_keeps_a_copy(no_ffmpeg: Settings):
    # Imported here so the core tests run without the optional [web] dependencies.
    from fastapi.testclient import TestClient

    from phobos.web.app import create_app

    for name in ("Beach", "Snow"):  # the second time replaces the first
        app = create_app(no_ffmpeg)
        with TestClient(app, base_url=LOCAL, headers={"X-Phobos": "1"}) as client:
            assert client.post("/api/albums", json={"name": name}).status_code < 300
    (copy,) = (no_ffmpeg.data_dir / "backups").iterdir()
    assert copy.name == f"phobos-{dt.date.today().isoformat()}.db"
    with closing(sqlite3.connect(copy)) as conn:
        names = {name for (name,) in conn.execute("SELECT name FROM albums")}
    assert names == {"Beach", "Snow"}


def test_starting_the_app_copies_the_data_as_found(no_ffmpeg: Settings):
    from fastapi.testclient import TestClient

    from phobos.web.app import create_app

    database = no_ffmpeg.db_path
    database.parent.mkdir(exist_ok=True)
    add(database, "as found")  # a database the app has yet to upgrade
    with TestClient(create_app(no_ffmpeg), base_url=LOCAL) as client:
        assert client.get("/").status_code == 200
        (copy,) = (database.parent / "backups").iterdir()
        assert things(copy) == ["as found"]
        assert tables(copy) == {"things"} < tables(database)
