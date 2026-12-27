"""Filesystem helpers: supported formats, Windows and WSL path handling, library naming."""

from __future__ import annotations

import contextlib
import os
import re
import stat
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path, PurePosixPath

# Running on Windows itself; under WSL this is False, and drives are at /mnt/<letter>.
WINDOWS = os.name == "nt"

IMAGE_EXTS = {
    ".jpg", ".jpeg", ".png", ".webp", ".gif", ".bmp", ".tif", ".tiff",
    ".heic", ".heif", ".avif",
}  # fmt: skip
VIDEO_EXTS = {
    ".mp4", ".m4v", ".mov", ".webm", ".mkv", ".avi", ".3gp", ".mts", ".m2ts", ".wmv",
}  # fmt: skip

MIME_TYPES = {
    ".jpg": "image/jpeg", ".jpeg": "image/jpeg", ".png": "image/png",
    ".webp": "image/webp", ".gif": "image/gif", ".bmp": "image/bmp",
    ".tif": "image/tiff", ".tiff": "image/tiff", ".heic": "image/heic",
    ".heif": "image/heif", ".avif": "image/avif",
    # QuickTime files from phones are almost always H.264/HEVC in an MP4-compatible
    # container; announcing them as video/mp4 lets Firefox and Chromium try to play them.
    ".mp4": "video/mp4", ".m4v": "video/mp4", ".mov": "video/mp4",
    ".webm": "video/webm", ".mkv": "video/x-matroska", ".avi": "video/x-msvideo",
    ".3gp": "video/3gpp", ".mts": "video/mp2t", ".m2ts": "video/mp2t",
    ".wmv": "video/x-ms-wmv",
}  # fmt: skip

_WIN_PATH = re.compile(r"^(?P<drive>[a-zA-Z]):[\\/]*(?P<rest>.*)$")


def media_kind(path: str | Path) -> str | None:
    ext = Path(path).suffix.lower()
    if ext in IMAGE_EXTS:
        return "image"
    if ext in VIDEO_EXTS:
        return "video"
    return None


def mime_type(path: str | Path) -> str:
    return MIME_TYPES.get(Path(path).suffix.lower(), "application/octet-stream")


def normalize_input_path(raw: str) -> Path:
    r"""Turn a user-typed path into one this system can open.

    Accepts Windows paths pasted from Explorer, quoted paths, and ``~``. Under WSL,
    ``C:\Users\me\Pictures`` is ``/mnt/c/Users/me/Pictures``.
    """
    text = raw.strip().strip('"').strip("'").strip()
    if not text:
        raise ValueError("empty path")
    m = _WIN_PATH.match(text)
    if m:
        rest = m.group("rest").replace("\\", "/").strip("/")
        if WINDOWS:  # "C:" alone would be the current folder of that drive
            return Path(f"{m.group('drive').upper()}:\\" + rest.replace("/", "\\"))
        return Path(PurePosixPath("/mnt", m.group("drive").lower(), rest))
    return Path(text).expanduser()


def to_windows_path(path: Path, distro: str | None = None) -> str | None:
    r"""How Windows Explorer can reach a path of WSL (``/mnt/d/x`` -> ``D:\x``).

    Linux paths go through the ``\\wsl.localhost\<distro>`` share. Returns None
    outside WSL, on Windows too: there the path is already the one Explorer uses.
    """
    if WINDOWS:
        return None
    parts = path.parts
    if len(parts) >= 3 and parts[1] == "mnt" and len(parts[2]) == 1:
        return f"{parts[2].upper()}:\\" + "\\".join(parts[3:])
    if not distro:
        return None
    return f"\\\\wsl.localhost\\{distro}" + "\\".join(("", *parts[1:]))


def library_rel_path(taken_at: datetime, sha256: str, ext: str) -> str:
    """Destination of an imported file, relative to the library root.

    ``2024/07/20240715_143012_ab12cd34.jpg`` - sortable, human-browsable, and
    collision-free thanks to the content hash suffix.
    """
    stamp = taken_at.strftime("%Y%m%d_%H%M%S")
    return f"{taken_at:%Y}/{taken_at:%m}/{stamp}_{sha256[:8]}{ext.lower()}"


def _is_hidden(path: Path) -> bool:
    """Whether to leave a file or folder out: hidden ones (by their name, and on Windows also
    by their attribute, like AppData), the Recycle Bin and other system folders."""
    if path.name.startswith(".") or path.name.lower() in _SKIP_DIRS:
        return True
    if not WINDOWS:
        return False
    try:
        attributes = getattr(path.lstat(), "st_file_attributes", 0)
        return bool(attributes & stat.FILE_ATTRIBUTE_HIDDEN)
    except OSError:
        return False


def iter_media_files(
    root: Path, *, recursive: bool = True, skip: tuple[Path, ...] = (), archives: bool = False
) -> Iterator[Path]:
    """Yield supported media files under ``root``, sorted. Hidden entries and the ``skip``
    folders are left out.

    With ``archives``, ``.zip`` files are yielded too (their contents are read later).
    """

    def wanted(p: Path) -> bool:
        return media_kind(p) is not None or (archives and p.suffix.lower() == ".zip")

    if root.is_file():
        if wanted(root):
            yield root
        return
    if any(root != s and root.is_relative_to(s) for s in skip):
        return
    found: list[Path] = []
    for folder, dirs, names in os.walk(root):  # folders that can't be read are left out
        here = Path(folder)
        dirs[:] = [d for d in dirs if here / d not in skip and not _is_hidden(here / d)]
        found += [p for p in map(here.joinpath, names) if wanted(p) and not _is_hidden(p)]
        if not recursive:
            break
    for p in sorted(found):
        if p.is_file():
            yield p


# --------------------------------------------------------------------------- folder browser

_SKIP_DIRS = {"$recycle.bin", "system volume information", "$windows.~bt", "$windows.~ws"}
_SKIP_USERS = {"public", "default", "default user", "all users"}
# "Pictures" as Explorer names it on disk in common Windows languages.
_PICTURES_NAMES = (
    "Pictures",
    "Imágenes",
    "Images",
    "Bilder",
    "Immagini",
    "Imagens",
    "Afbeeldingen",
)
MAX_LISTED_DIRS = 2000


def _is_dir(path: Path) -> bool:
    """``Path.is_dir`` that treats unreadable entries (e.g. locked Windows profiles) as absent."""
    try:
        return path.is_dir()
    except OSError:
        return False


def _can_open(path: Path) -> bool:
    """Whether ``path`` is a folder whose contents can be listed. Another user's (e.g. the Guest
    account's) can be there and yet be closed to this one."""
    try:
        with os.scandir(path):
            return True
    except OSError:
        return False


def _windows_drives() -> list[str]:
    """The drives of this Windows computer, like ``C:\\`` (USB ones and memory cards too)."""
    import ctypes  # noqa: PLC0415 - windll only exists on Windows

    letters = ctypes.windll.kernel32.GetLogicalDrives()  # type: ignore[attr-defined]
    return [f"{chr(ord('A') + n)}:\\" for n in range(26) if letters >> n & 1]


def browse_roots(mnt: Path = Path("/mnt")) -> list[dict[str, str]]:
    """Starting points for the folder picker: Windows Pictures folders, drives, home."""
    if WINDOWS:
        roots = _pictures_folders(Path.home())
        # A card reader without a card has a letter, but no folder.
        roots += [{"label": d[:2], "path": d} for d in _windows_drives() if _can_open(Path(d))]
        roots.append({"label": "Your user folder", "path": str(Path.home())})
        return roots
    roots = []
    drives = sorted(
        p for p in (mnt.iterdir() if _is_dir(mnt) else []) if len(p.name) == 1 and _is_dir(p)
    )
    for drive in drives:
        users = drive / "Users"
        if not _is_dir(users):
            continue
        try:
            for user in sorted(users.iterdir()):
                if user.name.lower() in _SKIP_USERS:
                    continue
                roots += _pictures_folders(user)
        except OSError:
            continue
    roots += [{"label": f"{d.name.upper()}:", "path": str(d)} for d in drives if _can_open(d)]
    roots.append({"label": "Linux home", "path": str(Path.home())})
    return roots


def _pictures_folders(user: Path) -> list[dict[str, str]]:
    """The user's Pictures folder(s), including OneDrive-redirected and localised ones."""
    bases = [(user, "")]
    with contextlib.suppress(OSError):
        bases += [(d, f" ({d.name})") for d in sorted(user.glob("OneDrive*")) if _is_dir(d)]
    found = []
    for base, suffix in bases:
        for name in _PICTURES_NAMES:
            pics = base / name
            if _can_open(pics):
                found.append({"label": f"{name}{suffix}", "path": str(pics)})
                break
    return found


def list_folder(path: Path) -> dict:
    """Subfolders of ``path`` and how many supported media files sit directly in it."""
    dirs: list[dict[str, str]] = []
    media_files = 0
    with os.scandir(path) as it:
        for entry in it:
            name = entry.name
            if name.startswith((".", "$")) or _is_hidden(path / name):
                continue
            try:
                if entry.is_dir():
                    dirs.append({"name": name, "path": entry.path})
                elif entry.is_file() and media_kind(name):
                    media_files += 1
            except OSError:  # broken links, permission problems on DrvFs
                continue
    dirs.sort(key=lambda d: d["name"].casefold())
    return {
        "path": str(path),
        "parent": str(path.parent) if path.parent != path else None,
        "dirs": dirs[:MAX_LISTED_DIRS],
        "truncated": len(dirs) > MAX_LISTED_DIRS,
        "media_files": media_files,
    }
