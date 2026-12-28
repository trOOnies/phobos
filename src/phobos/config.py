"""Application settings.

Settings are resolved in this order (later wins):

1. Built-in defaults.
2. A YAML config file: ``--config``, else ``$PHOBOS_CONFIG``, else
   ``~/.config/phobos/config.yaml`` (only if it exists).
3. Environment variables ``PHOBOS_LIBRARY_DIR`` / ``PHOBOS_DATA_DIR``, and
   ``PHOBOS_ALLOWED_HOSTS`` (separated by commas).

Two directories matter:

* ``library_dir`` holds the original files, organised as ``YYYY/MM/<file>``.
  It is plain files and folders, usable without Phobos.
* ``data_dir`` holds the SQLite database and the thumbnail/preview cache.
  Under WSL it must be on the Linux filesystem (not ``/mnt/<drive>``) because
  SQLite locking is unreliable on DrvFs and it is read constantly while browsing.
  On Windows it is ``%LOCALAPPDATA%\\phobos``.
"""

from __future__ import annotations

import ipaddress
import os
import shutil
from dataclasses import dataclass, field, fields
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from phobos import paths

DEFAULT_CONFIG_PATH = Path("~/.config/phobos/config.yaml")

LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")  # names that only ever mean this computer
WILDCARD_BINDS = ("", "0.0.0.0", "::")  # "every address" when bound to: not names to allow
# Set by ``phobos.web.__main__`` to its --host, for the worker of the reloader.
HOST_ENV = "PHOBOS_HOST"
ALLOWED_HOSTS_ENV = "PHOBOS_ALLOWED_HOSTS"

# What a detection server can be asked to find (faces for now).
DETECTOR_KINDS = ("faces",)
# How a photo reaches a detection server: its pixels, or the path of a file it can read
# (only for a server on this computer); auto: the path exactly when the server is local.
DETECTOR_INPUTS = ("image", "path", "auto")
# Photos Clean up checks at once when analysis_workers is left at 0 (automatic).
MAX_AUTO_ANALYSIS_WORKERS = 8


def is_local_url(url: str) -> bool:
    """Whether a server address is on this computer (localhost or a loopback IP)."""
    host = (urlsplit(url).hostname or "").lower()
    if host == "localhost" or host.endswith(".localhost"):
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


def _data_home() -> Path:
    if paths.WINDOWS:
        return Path(os.environ.get("LOCALAPPDATA") or "~/AppData/Local").expanduser()
    return Path(os.environ.get("XDG_DATA_HOME") or "~/.local/share").expanduser()


@dataclass
class Settings:
    library_dir: Path = field(default_factory=lambda: Path("~/Phobos").expanduser())
    data_dir: Path = field(default_factory=lambda: _data_home() / "phobos")
    host: str = "127.0.0.1"
    port: int = 8005
    # Executables for video support; resolved from PATH when left empty.
    ffmpeg: str | None = None
    ffprobe: str | None = None
    # IANA name used to convert UTC video timestamps to local time.
    # Empty means "the system's local timezone".
    timezone: str | None = None
    thumb_size: int = 360  # short side, px (grid tiles are square crops)
    preview_size: int = 2048  # long side, px (lightbox)
    import_workers: int = 4
    # Photos Clean up checks at once (black borders, screens, posts...), each on a CPU
    # core; 0 means automatic: one per core, up to MAX_AUTO_ANALYSIS_WORKERS.
    analysis_workers: int = 0
    # More names to answer to (e.g. a LAN IP if you bind to 0.0.0.0), or "*" for any.
    allowed_hosts: list[str] = field(default_factory=list)
    # Detection servers by what they find, e.g. {"faces": "http://127.0.0.1:8010/detect"}
    # (see phobos.detect). Photos are sent to them, so keep them on this computer.
    detectors: dict[str, str] = field(default_factory=dict)
    detector_timeout: float = 60  # seconds per photo
    # image | path | auto (see DETECTOR_INPUTS and phobos.detect)
    detector_input: str = "image"

    def __post_init__(self) -> None:
        if not isinstance(self.detectors, dict):
            raise ValueError("detectors must be a mapping, e.g. {faces: http://...}")
        unknown = set(self.detectors) - set(DETECTOR_KINDS)
        if unknown:
            raise ValueError(f"unknown detectors {sorted(unknown)}; known: {list(DETECTOR_KINDS)}")
        self.detectors = {k: str(v).strip() for k, v in self.detectors.items() if v}
        if isinstance(self.analysis_workers, bool) or not isinstance(self.analysis_workers, int):
            raise ValueError("analysis_workers must be a whole number (0 = automatic)")
        if self.analysis_workers < 0:
            raise ValueError("analysis_workers can't be negative (0 = automatic)")
        if self.analysis_workers == 0:
            self.analysis_workers = min(MAX_AUTO_ANALYSIS_WORKERS, os.cpu_count() or 1)
        if self.detector_input not in DETECTOR_INPUTS:
            raise ValueError(f"detector_input must be one of {list(DETECTOR_INPUTS)}")
        if self.detector_input == "path":
            remote = [k for k, url in self.detectors.items() if not is_local_url(url)]
            if remote:
                raise ValueError(
                    "detector_input: path only works with a detector on this computer "
                    f"(localhost / 127.0.0.1), not the {', '.join(remote)} one; "
                    "use image or auto instead"
                )
        self.library_dir = Path(self.library_dir).expanduser().resolve()
        self.data_dir = Path(self.data_dir).expanduser().resolve()
        self.ffmpeg = self.ffmpeg or shutil.which("ffmpeg")
        self.ffprobe = self.ffprobe or shutil.which("ffprobe")

    def host_names(self) -> list[str]:
        """The names Phobos answers to: this computer's, its ``host`` and ``allowed_hosts``."""
        hosts = [*LOCAL_HOSTS, *self.allowed_hosts]
        if self.host.strip("[]") not in WILDCARD_BINDS:
            hosts.append(self.host)
        names = (str(host).strip().strip("[]").lower() for host in hosts)
        return list(dict.fromkeys(name for name in names if name))

    @property
    def db_path(self) -> Path:
        return self.data_dir / "phobos.db"

    @property
    def cache_dir(self) -> Path:
        return self.data_dir / "cache"

    @property
    def backups_dir(self) -> Path:
        """The copies of the database, one a day."""
        return self.data_dir / "backups"

    @property
    def incoming_dir(self) -> Path:
        """Scratch space for browser uploads (same FS as data_dir)."""
        return self.data_dir / "incoming"

    def detector_sends_path(self, kind: str) -> bool:
        """Whether the ``kind`` detector gets a file path instead of the picture."""
        url = self.detectors.get(kind, "")
        if self.detector_input == "auto":
            return is_local_url(url)
        return self.detector_input == "path" and is_local_url(url)

    def ensure_dirs(self) -> None:
        for d in (self.library_dir, self.data_dir, self.cache_dir, self.incoming_dir):
            d.mkdir(parents=True, exist_ok=True)

    def warnings(self) -> list[str]:
        out = []
        if is_windows_mount(self.data_dir):
            out.append(
                f"data_dir {self.data_dir} is on a Windows drive: the database and cache "
                "will be slow and SQLite locking may misbehave. Use a Linux path."
            )
        if is_windows_mount(self.library_dir):
            out.append(
                f"library_dir {self.library_dir} is on a Windows drive: imports and "
                "opening originals will be slower (browsing uses the cache and stays fast)."
            )
        if not self.ffmpeg or not self.ffprobe:
            out.append(
                "ffmpeg/ffprobe not found: videos will import, but without thumbnails "
                "and with limited metadata. Install with: "
                + (
                    "winget install Gyan.FFmpeg (in PowerShell), then start Phobos again"
                    if paths.WINDOWS
                    else "sudo apt install ffmpeg"
                )
            )
        for kind, url in self.detectors.items():
            if not is_local_url(url):
                out.append(
                    f"the {kind} detector {url} is not on this computer: photos sent to it "
                    "for detection leave your machine."
                )
        return out


def is_windows_mount(path: Path) -> bool:
    """Whether a path is on a Windows drive seen from WSL."""
    if paths.WINDOWS:
        return False
    parts = Path(path).parts
    return len(parts) >= 3 and parts[1] == "mnt" and len(parts[2]) == 1


def load_settings(config_path: str | Path | None = None, **overrides: Any) -> Settings:
    values: dict[str, Any] = {}
    path = config_path or os.environ.get("PHOBOS_CONFIG")
    if path is None and DEFAULT_CONFIG_PATH.expanduser().exists():
        path = DEFAULT_CONFIG_PATH
    if path is not None:
        path = Path(path).expanduser()
        with path.open(encoding="utf-8") as fh:
            data = yaml.safe_load(fh) or {}
        if not isinstance(data, dict):
            raise ValueError(f"{path}: expected a mapping at the top level")
        known = {f.name for f in fields(Settings)}
        unknown = set(data) - known
        if unknown:
            raise ValueError(f"{path}: unknown settings {sorted(unknown)}")
        values.update(data)
    for env, key in (
        ("PHOBOS_LIBRARY_DIR", "library_dir"),
        ("PHOBOS_DATA_DIR", "data_dir"),
        (HOST_ENV, "host"),
    ):
        if os.environ.get(env):
            values[key] = os.environ[env]
    if os.environ.get(ALLOWED_HOSTS_ENV):
        values["allowed_hosts"] = os.environ[ALLOWED_HOSTS_ENV].split(",")
    values.update({k: v for k, v in overrides.items() if v is not None})
    return Settings(**values)
