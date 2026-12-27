"""A copy of the database for each of the last days, written when the app starts and closes.

They are in ``backups/``, next to the database, to go back to if something you did or a bug
spoils it. They are on the same disk, so they don't replace a backup kept somewhere else.

This file is the same in implicated, pamela, persephone, phobos, plasma and ptili. Change it in
all of them.
"""

from __future__ import annotations

import datetime as dt
import glob
import logging
import sqlite3
from contextlib import closing
from pathlib import Path

FOLDER = "backups"
BACKUPS_KEPT = 14
A_DAY = "-".join("[0-9]" * digits for digits in (4, 2, 2))  # YYYY-MM-DD, as a glob pattern

logger = logging.getLogger(__name__)


def back_up_on_starting(database: Path) -> None:
    """Write today's copy of ``database``, if there is none yet. Call it before opening the
    database, which may upgrade it: the copy has the data as found. It is also the only one of
    the day when the app is killed, as when its window is closed."""
    if not copy_path(database, dt.date.today()).exists():
        _back_up(database)


def back_up_on_closing(database: Path) -> None:
    """Write today's copy of ``database``, over an earlier one of the day."""
    _back_up(database)


def _back_up(database: Path) -> None:
    """Write today's copy. A failure is only logged: the app starts and closes all the same."""
    try:
        daily_backup(database, dt.date.today())
    except (OSError, sqlite3.Error):
        logger.exception("Couldn't write today's copy of %s", database)


def copy_path(database: Path, day: dt.date) -> Path:
    """Where the copy of ``database`` for ``day`` goes: ``backups/<its name>-YYYY-MM-DD.db``."""
    return database.parent / FOLDER / f"{database.stem}-{day.isoformat()}{database.suffix}"


def daily_backup(database: Path, day: dt.date, keep: int = BACKUPS_KEPT) -> Path | None:
    """Write the copy of ``database`` for ``day``, over an earlier one of that day, and keep the
    ``keep`` latest ones. None if there is no database yet.

    It is written under another name first, so a copy cut short never replaces a good one."""
    if not database.is_file():
        return None
    final = copy_path(database, day)
    folder = final.parent
    folder.mkdir(exist_ok=True)
    partial = folder / f"{database.name}.partial"
    _discard(partial)  # one cut short before
    try:
        _copy(database, partial)
        partial.replace(final)
    finally:
        _discard(partial)
    copies = f"{glob.escape(database.stem)}-{A_DAY}{glob.escape(database.suffix)}"
    for old in sorted(folder.glob(copies))[:-keep]:
        old.unlink()
    return final


def _copy(database: Path, dest: Path) -> None:
    """Copy the database into one self-contained file. SQLite's backup API takes a consistent
    copy even while something is writing."""
    with closing(sqlite3.connect(database)) as source, closing(sqlite3.connect(dest)) as copy:
        source.backup(copy)
        copy.execute("PRAGMA journal_mode = DELETE")  # no -wal file next to the copy


def _discard(partial: Path) -> None:
    for path in (partial, partial.with_name(f"{partial.name}-journal")):
        path.unlink(missing_ok=True)
