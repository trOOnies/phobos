"""SQLite storage.

SQLite (stdlib ``sqlite3``) fits a single-user local app: zero setup, one file
to back up, and fast enough for hundreds of thousands of items. WAL mode lets
the import job write while the web UI reads.

Schema changes are applied as numbered migrations tracked in ``PRAGMA user_version``.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import date
from pathlib import Path

MIGRATIONS: list[str] = [
    # 1 - initial schema
    """
    CREATE TABLE media (
        id              INTEGER PRIMARY KEY,
        sha256          TEXT NOT NULL UNIQUE,
        kind            TEXT NOT NULL CHECK (kind IN ('image', 'video')),
        rel_path        TEXT NOT NULL UNIQUE,
        original_name   TEXT NOT NULL,
        mime            TEXT NOT NULL,
        size            INTEGER NOT NULL,
        width           INTEGER,
        height          INTEGER,
        duration        REAL,
        taken_at        TEXT NOT NULL,
        taken_at_source TEXT NOT NULL,
        camera_make     TEXT,
        camera_model    TEXT,
        latitude        REAL,
        longitude       REAL,
        description     TEXT NOT NULL DEFAULT '',
        favorite        INTEGER NOT NULL DEFAULT 0,
        imported_at     TEXT NOT NULL,
        deleted_at      TEXT
    );
    CREATE INDEX media_timeline ON media (taken_at DESC, id DESC) WHERE deleted_at IS NULL;
    CREATE INDEX media_trash ON media (deleted_at) WHERE deleted_at IS NOT NULL;

    CREATE TABLE albums (
        id             INTEGER PRIMARY KEY,
        name           TEXT NOT NULL,
        description    TEXT NOT NULL DEFAULT '',
        cover_media_id INTEGER REFERENCES media (id) ON DELETE SET NULL,
        created_at     TEXT NOT NULL,
        updated_at     TEXT NOT NULL
    );
    CREATE TABLE album_media (
        album_id INTEGER NOT NULL REFERENCES albums (id) ON DELETE CASCADE,
        media_id INTEGER NOT NULL REFERENCES media (id) ON DELETE CASCADE,
        added_at TEXT NOT NULL,
        PRIMARY KEY (album_id, media_id)
    );
    CREATE INDEX album_media_media ON album_media (media_id);

    CREATE TABLE tags (
        id   INTEGER PRIMARY KEY,
        name TEXT NOT NULL UNIQUE COLLATE NOCASE
    );
    CREATE TABLE media_tags (
        media_id INTEGER NOT NULL REFERENCES media (id) ON DELETE CASCADE,
        tag_id   INTEGER NOT NULL REFERENCES tags (id) ON DELETE CASCADE,
        PRIMARY KEY (media_id, tag_id)
    );
    CREATE INDEX media_tags_tag ON media_tags (tag_id);
    """,
    # 2 - import history (which folder was imported when) and the duplicates each run found
    """
    CREATE TABLE imports (
        id          INTEGER PRIMARY KEY,
        kind        TEXT NOT NULL CHECK (kind IN ('import', 'rescan', 'upload')),
        path        TEXT NOT NULL,
        recursive   INTEGER NOT NULL DEFAULT 1,
        status      TEXT NOT NULL,
        started_at  TEXT NOT NULL,
        finished_at TEXT,
        total       INTEGER NOT NULL DEFAULT 0,
        imported    INTEGER NOT NULL DEFAULT 0,
        duplicates  INTEGER NOT NULL DEFAULT 0,
        skipped     INTEGER NOT NULL DEFAULT 0,
        failed      INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX imports_started ON imports (started_at DESC, id DESC);

    CREATE TABLE import_duplicates (
        import_id INTEGER NOT NULL REFERENCES imports (id) ON DELETE CASCADE,
        source    TEXT NOT NULL,
        media_id  INTEGER NOT NULL REFERENCES media (id) ON DELETE CASCADE,
        PRIMARY KEY (import_id, source)
    );
    CREATE INDEX import_duplicates_media ON import_duplicates (media_id);
    """,
    # 3 - cached image analysis for the cleanup tool (black borders, blank shots)
    """
    CREATE TABLE media_analysis (
        media_id    INTEGER PRIMARY KEY REFERENCES media (id) ON DELETE CASCADE,
        sha256      TEXT NOT NULL,
        version     INTEGER NOT NULL,
        crop_left   REAL,
        crop_top    REAL,
        crop_right  REAL,
        crop_bottom REAL,
        mean        REAL,
        stddev      REAL,
        error       TEXT,
        analyzed_at TEXT NOT NULL
    );
    """,
    # 4 - place names (from GPS via the offline gazetteer, or typed in) and people & pets
    """
    ALTER TABLE media ADD COLUMN city TEXT;
    ALTER TABLE media ADD COLUMN region TEXT;
    ALTER TABLE media ADD COLUMN country TEXT;
    -- gps: looked up from the coordinates (all three NULL when nowhere near a town)
    -- manual: typed in by the user, never overwritten by a lookup, NULL: not looked up yet
    ALTER TABLE media ADD COLUMN place_source TEXT;
    CREATE INDEX media_place ON media (country, city) WHERE deleted_at IS NULL;

    CREATE TABLE people (
        id             INTEGER PRIMARY KEY,
        name           TEXT NOT NULL UNIQUE COLLATE NOCASE,
        kind           TEXT NOT NULL DEFAULT 'person' CHECK (kind IN ('person', 'animal')),
        cover_media_id INTEGER REFERENCES media (id) ON DELETE SET NULL,
        created_at     TEXT NOT NULL
    );
    CREATE TABLE media_people (
        media_id  INTEGER NOT NULL REFERENCES media (id) ON DELETE CASCADE,
        person_id INTEGER NOT NULL REFERENCES people (id) ON DELETE CASCADE,
        PRIMARY KEY (media_id, person_id)
    );
    CREATE INDEX media_people_person ON media_people (person_id);
    """,
    # 5 - a built-in "You" that can't be removed, so the user can tag themselves.
    # Someone already called "You" becomes that person (keeping their photos).
    """
    ALTER TABLE people ADD COLUMN is_self INTEGER NOT NULL DEFAULT 0;
    UPDATE people SET is_self = 1, name = 'You', kind = 'person' WHERE name = 'You' COLLATE NOCASE;
    INSERT INTO people (name, kind, is_self, created_at)
        SELECT 'You', 'person', 1, strftime('%Y-%m-%dT%H:%M:%S', 'now', 'localtime')
        WHERE NOT EXISTS (SELECT 1 FROM people WHERE is_self = 1);
    CREATE UNIQUE INDEX people_self ON people (is_self) WHERE is_self = 1;
    """,
    # 6 - favorite albums (listed first)
    """
    ALTER TABLE albums ADD COLUMN favorite INTEGER NOT NULL DEFAULT 0;
    """,
    # 7 - where someone's face is in a photo: a box as fractions (0-1) of the upright
    # picture, all NULL when they're only marked as being in it
    """
    ALTER TABLE media_people ADD COLUMN face_x REAL;
    ALTER TABLE media_people ADD COLUMN face_y REAL;
    ALTER TABLE media_people ADD COLUMN face_w REAL;
    ALTER TABLE media_people ADD COLUMN face_h REAL;
    """,
    # 8 - everyone tagged in a photo has a face box: tags without one (and so all tags on
    # videos) are dropped, and the box can no longer be left out
    """
    CREATE TABLE media_people_new (
        media_id  INTEGER NOT NULL REFERENCES media (id) ON DELETE CASCADE,
        person_id INTEGER NOT NULL REFERENCES people (id) ON DELETE CASCADE,
        face_x    REAL NOT NULL,
        face_y    REAL NOT NULL,
        face_w    REAL NOT NULL CHECK (face_w > 0),
        face_h    REAL NOT NULL CHECK (face_h > 0),
        PRIMARY KEY (media_id, person_id)
    );
    INSERT INTO media_people_new (media_id, person_id, face_x, face_y, face_w, face_h)
        SELECT mp.media_id, mp.person_id, mp.face_x, mp.face_y, mp.face_w, mp.face_h
        FROM media_people mp JOIN media m ON m.id = mp.media_id
        WHERE m.kind = 'image' AND mp.face_x IS NOT NULL AND mp.face_y IS NOT NULL
          AND mp.face_w > 0 AND mp.face_h > 0;
    DROP TABLE media_people;
    ALTER TABLE media_people_new RENAME TO media_people;
    CREATE INDEX media_people_person ON media_people (person_id);
    """,
    # 9 - screenshots of several monitors: a JSON list of [left, top, right, bottom]
    # boxes (fractions), one per screen, or NULL
    """
    ALTER TABLE media_analysis ADD COLUMN screens TEXT;
    """,
    # 10 - when someone was tagged in a photo: the first one is their cover until another
    # is picked. Older tags didn't record it; the photo's import time stands in.
    """
    ALTER TABLE media_people ADD COLUMN tagged_at TEXT;
    UPDATE media_people SET tagged_at = (SELECT imported_at FROM media WHERE id = media_id);
    """,
    # 11 - how much space Clean up saves. A trashed item remembers the Clean up category it
    # was removed from (NULL: trashed by hand) and, for a crop that replaced it, the size of
    # the edited copy kept instead. Every permanently deleted file leaves a row in ``freed``,
    # which outlives the media row.
    """
    ALTER TABLE media ADD COLUMN trash_reason TEXT;
    ALTER TABLE media ADD COLUMN trash_replacement_size INTEGER NOT NULL DEFAULT 0;
    CREATE TABLE freed (
        id               INTEGER PRIMARY KEY,
        purged_at        TEXT NOT NULL,
        reason           TEXT,
        kind             TEXT NOT NULL,
        size             INTEGER NOT NULL,
        replacement_size INTEGER NOT NULL DEFAULT 0
    );
    CREATE INDEX freed_reason ON freed (reason);
    """,
    # 12 - face detection. A built-in "Unknown" holds the faces a detection server found
    # that nobody has named yet; a photo can have several of them, so every face gets an
    # id and only named people are limited to one box per photo (``unknown`` mirrors
    # people.is_unknown for that index). ``score`` is the detector's confidence (NULL for
    # boxes drawn by hand). ``face_scans`` remembers which photos (by content) were
    # already sent to the detector. Someone already called "Unknown" becomes the built-in.
    """
    ALTER TABLE people ADD COLUMN is_unknown INTEGER NOT NULL DEFAULT 0;
    UPDATE people SET is_unknown = 1, name = 'Unknown'
        WHERE name = 'Unknown' COLLATE NOCASE AND NOT is_self;
    INSERT INTO people (name, kind, is_unknown, created_at)
        SELECT 'Unknown', 'person', 1, strftime('%Y-%m-%dT%H:%M:%S', 'now', 'localtime')
        WHERE NOT EXISTS (SELECT 1 FROM people WHERE is_unknown = 1);
    CREATE UNIQUE INDEX people_unknown ON people (is_unknown) WHERE is_unknown = 1;

    CREATE TABLE media_people_new (
        id        INTEGER PRIMARY KEY,
        media_id  INTEGER NOT NULL REFERENCES media (id) ON DELETE CASCADE,
        person_id INTEGER NOT NULL REFERENCES people (id) ON DELETE CASCADE,
        face_x    REAL NOT NULL,
        face_y    REAL NOT NULL,
        face_w    REAL NOT NULL CHECK (face_w > 0),
        face_h    REAL NOT NULL CHECK (face_h > 0),
        tagged_at TEXT,
        unknown   INTEGER NOT NULL DEFAULT 0,
        score     REAL
    );
    INSERT INTO media_people_new
        (media_id, person_id, face_x, face_y, face_w, face_h, tagged_at, unknown)
        SELECT mp.media_id, mp.person_id, mp.face_x, mp.face_y, mp.face_w, mp.face_h,
               mp.tagged_at, p.is_unknown
        FROM media_people mp JOIN people p ON p.id = mp.person_id ORDER BY mp.rowid;
    DROP TABLE media_people;
    ALTER TABLE media_people_new RENAME TO media_people;
    CREATE INDEX media_people_person ON media_people (person_id);
    CREATE INDEX media_people_media ON media_people (media_id);
    CREATE UNIQUE INDEX media_people_once ON media_people (media_id, person_id) WHERE unknown = 0;

    CREATE TABLE face_scans (
        media_id   INTEGER PRIMARY KEY REFERENCES media (id) ON DELETE CASCADE,
        sha256     TEXT NOT NULL,
        faces      INTEGER NOT NULL,
        scanned_at TEXT NOT NULL
    );
    """,
    # 13 - screenshots of a post (Instagram and the like): the post's picture as a JSON
    # [left, top, right, bottom] box (fractions), or NULL
    """
    ALTER TABLE media_analysis ADD COLUMN post TEXT;
    """,
]


def connect(db_path: Path) -> sqlite3.Connection:
    conn = sqlite3.connect(db_path, timeout=30, isolation_level=None, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode = WAL")
    conn.execute("PRAGMA synchronous = NORMAL")
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


def migrate(conn: sqlite3.Connection) -> None:
    current = conn.execute("PRAGMA user_version").fetchone()[0]
    for version, script in enumerate(MIGRATIONS[current:], start=current + 1):
        with transaction(conn):
            for statement in filter(str.strip, script.split(";")):
                conn.execute(statement)
            conn.execute(f"PRAGMA user_version = {version}")


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Explicit transaction (the connection runs in autocommit mode otherwise)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def init_db(db_path: Path) -> None:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = connect(db_path)
    try:
        migrate(conn)
    finally:
        conn.close()


def backup(db_path: Path, dest: Path) -> None:
    """Consistent online copy of the database, one self-contained file (safe while the app
    runs)."""
    src = connect(db_path)
    dst = sqlite3.connect(dest)
    try:
        src.backup(dst)
        dst.execute("PRAGMA journal_mode = DELETE")  # no -wal file next to the copy
    finally:
        dst.close()
        src.close()


BACKUPS_KEPT = 14


def daily_backup(db_path: Path, folder: Path, day: date, keep: int = BACKUPS_KEPT) -> Path:
    """The copy of ``day`` in ``folder`` (``phobos-YYYY-MM-DD.db``, replaced by a later one of the
    same day), keeping the ``keep`` latest. Written next to its final name first, so a copy cut
    short never replaces a good one."""
    folder.mkdir(parents=True, exist_ok=True)
    final = folder / f"phobos-{day.isoformat()}.db"
    partial = final.with_suffix(".partial")
    backup(db_path, partial)
    partial.replace(final)
    for old in sorted(folder.glob("phobos-????-??-??.db"))[:-keep]:
        old.unlink()
    return final
