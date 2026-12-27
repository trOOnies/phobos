"""A copy of the database for each of the last days, written when the app closes.

They are in ``backups/``, next to the database, to go back to if something you did or a bug
spoils it. They are on the same disk, so they don't replace a backup kept somewhere else.

This file is the same in implicated, persephone, phobos, plasma and ptili. Change it in all of
them.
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


def back_up_on_closing(database: Path) -> None:
    """Write today's copy of ``database``. A failure is only logged: it never stops the app
    from closing."""
    try:
        daily_backup(database, dt.date.today())
    except (OSError, sqlite3.Error):
        logger.exception("Couldn't write today's copy of %s", database)


def daily_backup(database: Path, day: dt.date, keep: int = BACKUPS_KEPT) -> Path | None:
    """The copy of ``database`` for ``day`` (``<its name>-YYYY-MM-DD.db``, replaced by a later
    one of the same day), keeping the ``keep`` latest ones. None if there is no database yet.

    It is written under another name first, so a copy cut short never replaces a good one."""
    if not database.is_file():
        return None
    folder = database.parent / FOLDER
    folder.mkdir(exist_ok=True)
    final = folder / f"{database.stem}-{day.isoformat()}{database.suffix}"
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
