"""Photos and videos inside ``.zip`` files, read defensively.

Zip files come from anywhere (phone backups, Google Takeout, a stranger's
download), so they are treated as hostile:

* Entry names are never used as paths. Each photo is streamed into a fresh
  random file name in Phobos' scratch folder (only its extension is kept), so a
  ``../../etc/passwd`` or absolute name can't write outside it ("zip slip").
* Only supported photo/video entries are read; symlinks, encrypted entries and
  zips inside the zip are refused (no recursion, so no nested zip bombs).
* Zip bombs: an archive may hold at most :data:`MAX_MEMBERS` entries and
  :data:`MAX_TOTAL_SIZE` of media; one entry at most :data:`MAX_MEMBER_SIZE`, and
  a big entry may not shrink more than :data:`MAX_RATIO` times. Overlapping
  entries (several names sharing the same compressed bytes) are rejected.
* Sizes in the zip are only claims: bytes are counted while streaming and an
  entry that grows past its declared size is cut off. The CRC is checked too.
* Entries are extracted one at a time and deleted after import, never all at
  once, and only if the disk keeps :data:`DISK_RESERVE` free afterwards.
"""

from __future__ import annotations

import itertools
import shutil
import stat
import threading
import uuid
import zipfile
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import IO

from phobos.paths import media_kind

ARCHIVE_EXTS = {".zip"}

KIB, MIB, GIB = 1024, 1024**2, 1024**3
MAX_MEMBERS = 100_000  # entries of any kind in one zip
MAX_MEMBER_SIZE = 16 * GIB  # one photo or video, uncompressed
MAX_TOTAL_SIZE = 256 * GIB  # all photos and videos of one zip, uncompressed
MAX_RATIO = 100  # uncompressed / compressed, for entries of at least RATIO_MIN_SIZE
RATIO_MIN_SIZE = 32 * MIB
DISK_RESERVE = 1 * GIB  # free space left on disk after extracting an entry
CHUNK = 1024 * 1024

# macOS resource forks and Windows thumbnails: never photos, often look like them.
_JUNK_DIRS = {"__macosx"}


class ArchiveError(Exception):
    """The zip (or one entry) is refused; the message says why, for the user."""


def is_archive(path: str | Path) -> bool:
    return Path(path).suffix.lower() in ARCHIVE_EXTS


@dataclass(frozen=True)
class Member:
    """A photo or video inside a zip file."""

    archive: Path
    info: zipfile.ZipInfo
    shown_as: str = ""  # how to name the zip to the user (default: its path)

    @property
    def _zip(self) -> str:
        return self.shown_as or str(self.archive)

    @property
    def name(self) -> str:
        """File name only (``Trip/IMG_1.jpg`` -> ``IMG_1.jpg``), safe to display."""
        return PurePosixPath(self.info.filename.replace("\\", "/")).name

    @property
    def label(self) -> str:
        """Short description for problem lists: ``Photos.zip/Trip/IMG_1.jpg``."""
        zip_name = PurePosixPath(self._zip.replace("\\", "/")).name
        return f"{zip_name}/{self.info.filename}"

    @property
    def source(self) -> str:
        """Where it came from, for the duplicates list: ``/mnt/c/x/Photos.zip/Trip/IMG_1.jpg``."""
        return f"{self._zip}/{self.info.filename}"

    @property
    def modified(self) -> datetime | None:
        """The entry's timestamp (local time), when the zip has a plausible one."""
        try:
            stamp = datetime(*self.info.date_time)
        except ValueError:
            return None
        # 1980-01-01 is the zip format's "unknown"; the future is a broken clock.
        return stamp if datetime(1980, 1, 2) <= stamp <= datetime.now() else None


@dataclass(frozen=True)
class Refused:
    """An entry that looked like a photo or video but won't be read, and why."""

    label: str
    reason: str


def _is_symlink(info: zipfile.ZipInfo) -> bool:
    return info.create_system == 3 and stat.S_ISLNK(info.external_attr >> 16)


def _parts(info: zipfile.ZipInfo) -> tuple[str, ...]:
    return PurePosixPath(info.filename.replace("\\", "/")).parts


def _is_junk(info: zipfile.ZipInfo) -> bool:
    parts = [p for p in _parts(info) if p != ".."]
    return any(p.lower() in _JUNK_DIRS for p in parts[:-1]) or any(p.startswith(".") for p in parts)


def _check_overlaps(infos: list[zipfile.ZipInfo]) -> None:
    """Reject entries whose data overlaps another's: the trick behind the worst zip bombs.

    (Python only checks this itself from 3.12.2 / 3.11.8 / 3.10.14 on.)
    """
    ordered = sorted((i for i in infos if not i.is_dir()), key=lambda i: i.header_offset)
    for a, b in itertools.pairwise(ordered):
        # A local header is at least 30 bytes plus the name; data follows it.
        name_len = len(a.orig_filename.encode("utf-8", "replace"))
        end = a.header_offset + 30 + name_len + a.compress_size
        if b.header_offset < end:
            raise ArchiveError("the zip has overlapping entries (a zip bomb?)")


def scan(archive: Path, shown_as: str = "") -> tuple[list[Member], list[Refused]]:
    """The photos and videos in ``archive`` to import, and those refused.

    Other files (documents, music...) are ignored like in a folder import.
    Raises :class:`ArchiveError` if the whole zip is refused.
    """
    try:
        with zipfile.ZipFile(archive) as zf:
            infos = zf.infolist()
    except zipfile.BadZipFile as exc:
        raise ArchiveError(f"not a valid zip file ({exc})") from exc
    except (zipfile.LargeZipFile, NotImplementedError) as exc:
        raise ArchiveError(f"unsupported zip file ({exc})") from exc
    if len(infos) > MAX_MEMBERS:
        raise ArchiveError(f"the zip has {len(infos):,} entries; at most {MAX_MEMBERS:,} are read")
    _check_overlaps(infos)

    members: list[Member] = []
    refused: list[Refused] = []
    total = 0
    for info in infos:
        if info.is_dir() or _is_junk(info):
            continue
        member = Member(archive, info, shown_as)
        if is_archive(info.filename):
            refused.append(Refused(member.label, "zip files inside a zip are not opened"))
            continue
        if media_kind(member.name) is None:
            continue
        reason = _refusal(info)
        if reason:
            refused.append(Refused(member.label, reason))
            continue
        total += info.file_size
        members.append(member)
    if total > MAX_TOTAL_SIZE:
        raise ArchiveError(
            f"its photos and videos would take {total / GIB:,.1f} GiB unpacked; "
            f"at most {MAX_TOTAL_SIZE // GIB} GiB per zip"
        )
    return members, refused


def _refusal(info: zipfile.ZipInfo) -> str | None:
    if ".." in _parts(info):
        return "suspicious file name (it points outside the zip)"
    if info.flag_bits & 0x1:
        return "password-protected entries are not supported"
    if _is_symlink(info):
        return "links are not followed"
    if info.compress_type not in (zipfile.ZIP_STORED, zipfile.ZIP_DEFLATED, zipfile.ZIP_BZIP2,
                                  zipfile.ZIP_LZMA):  # fmt: skip
        return f"unsupported compression method {info.compress_type}"
    if info.file_size > MAX_MEMBER_SIZE:
        return f"too big ({info.file_size / GIB:,.1f} GiB unpacked)"
    if info.file_size >= RATIO_MIN_SIZE and info.file_size > MAX_RATIO * max(info.compress_size, 1):
        return "suspiciously compressible (a zip bomb?)"
    return None


def ensure_free_space(size: int, *folders: Path) -> None:
    """Refuse to write ``size`` bytes unless every folder's disk keeps :data:`DISK_RESERVE` free."""
    for folder in folders:
        free = shutil.disk_usage(folder).free
        if free - size < DISK_RESERVE:
            raise ArchiveError(
                f"not enough free disk space to unpack it ({size / MIB:,.0f} MiB needed, "
                f"{max(free - DISK_RESERVE, 0) / MIB:,.0f} MiB available in {folder})"
            )


@contextmanager
def extracted(
    src: IO[bytes], member: Member, scratch: Path, *, also_needs_room: tuple[Path, ...] = ()
) -> Iterator[Path]:
    """Stream one entry from ``src`` (``ZipFile.open`` of it) into a temp file; delete it after."""
    info = member.info
    ensure_free_space(info.file_size, scratch, *also_needs_room)
    # Never derive the path from the entry name: random name, known-good extension only.
    suffix = PurePosixPath(member.name).suffix.lower()
    dest = scratch / f"zip-{uuid.uuid4().hex}{suffix}"
    try:
        with dest.open("xb") as out:
            written = 0
            while chunk := src.read(CHUNK):
                written += len(chunk)
                if written > info.file_size:
                    raise ArchiveError("the entry is bigger than the zip says (a zip bomb?)")
                out.write(chunk)
        if written != info.file_size:
            raise ArchiveError("the entry is cut short (damaged zip?)")
        yield dest
    except zipfile.BadZipFile as exc:  # CRC mismatch, bad local header...
        raise ArchiveError(f"damaged entry ({exc})") from exc
    finally:
        dest.unlink(missing_ok=True)


class ZipCache:
    """A few open zip files shared by import workers (zip reads are thread-safe).

    Bounded so a folder full of zips doesn't run out of file handles; a zip is
    reopened if it was evicted. Members are opened under the lock so an
    eviction can't close a zip between lookup and open (an open member keeps
    the underlying file alive until it is closed).
    """

    def __init__(self, size: int = 8):
        self.size = size
        self._open: OrderedDict[Path, zipfile.ZipFile] = OrderedDict()
        self._lock = threading.Lock()

    def open_member(self, member: Member) -> IO[bytes]:
        with self._lock:
            zf = self._open.pop(member.archive, None)
            if zf is None:
                try:
                    zf = zipfile.ZipFile(member.archive)
                except zipfile.BadZipFile as exc:
                    raise ArchiveError(f"not a valid zip file ({exc})") from exc
            self._open[member.archive] = zf
            while len(self._open) > self.size:
                self._open.popitem(last=False)[1].close()
            try:
                return zf.open(member.info)
            except zipfile.BadZipFile as exc:
                raise ArchiveError(f"damaged entry ({exc})") from exc

    def close(self) -> None:
        with self._lock:
            for zf in self._open.values():
                zf.close()
            self._open.clear()
