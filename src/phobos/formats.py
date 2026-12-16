"""File formats: what each library file is (by its extension), and which formats Phobos
can convert photos and videos to.

A format groups the extensions that mean the same thing (``.jpg`` and ``.jpeg`` are both
JPEG). Conversions are only offered when this computer can actually write the format:
Pillow (with pillow-heif) for photos, ffmpeg's encoders for videos.
"""

from __future__ import annotations

import functools
import io
import subprocess
from dataclasses import dataclass
from pathlib import Path

from PIL import Image

from phobos import metadata as _metadata  # noqa: F401  (registers the HEIF opener/saver)


@dataclass(frozen=True)
class Format:
    name: str  # what the user sees, e.g. "HEIC"
    kind: str  # image | video
    exts: tuple[str, ...]  # the first is the one a converted file gets


FORMATS = [
    Format("JPEG", "image", (".jpg", ".jpeg")),
    Format("PNG", "image", (".png",)),
    Format("WebP", "image", (".webp",)),
    Format("HEIC", "image", (".heic", ".heif")),
    Format("AVIF", "image", (".avif",)),
    Format("GIF", "image", (".gif",)),
    Format("TIFF", "image", (".tif", ".tiff")),
    Format("BMP", "image", (".bmp",)),
    Format("MP4", "video", (".mp4", ".m4v")),
    Format("MOV", "video", (".mov",)),
    Format("WebM", "video", (".webm",)),
    Format("MKV", "video", (".mkv",)),
    Format("AVI", "video", (".avi",)),
    Format("3GP", "video", (".3gp",)),
    Format("MTS", "video", (".mts", ".m2ts")),
    Format("WMV", "video", (".wmv",)),
]
BY_NAME = {f.name.lower(): f for f in FORMATS}
BY_EXT = {ext: f for f in FORMATS for ext in f.exts}


def format_of(path: str | Path) -> Format | None:
    """The format of a file, from its extension."""
    return BY_EXT.get(Path(path).suffix.lower())


def find(name: str) -> Format | None:
    """A format by its name, ignoring case ("heic", "WebP"...)."""
    return BY_NAME.get(name.strip().lower())


# ------------------------------------------------------------------ what we can write

# Photo formats a converted photo can be saved in: format -> Pillow's name for it.
IMAGE_WRITERS = {"JPEG": "JPEG", "PNG": "PNG", "WebP": "WEBP", "AVIF": "AVIF", "HEIC": "HEIF"}
# Of those, the ones that keep an animation (GIFs, animated WebPs).
ANIMATED = {"WebP", "PNG"}


@functools.cache
def image_targets() -> tuple[str, ...]:
    """Photo formats this computer can write (tried once, on a tiny picture)."""
    out = []
    for name, pil in IMAGE_WRITERS.items():
        try:
            Image.new("RGB", (16, 16)).save(io.BytesIO(), pil)
        except Exception:
            continue
        out.append(name)
    return tuple(out)


@dataclass(frozen=True)
class VideoTarget:
    name: str
    video: str  # ffmpeg encoder
    audio: str
    video_args: tuple[str, ...]
    audio_args: tuple[str, ...]
    # codecs (as ffprobe names them) that can go into this container as they are
    copy_video: frozenset[str]
    copy_audio: frozenset[str]
    extra: tuple[str, ...] = ()


VIDEO_WRITERS = [
    VideoTarget(
        "MP4", "libx264", "aac",
        ("-preset", "medium", "-crf", "20", "-pix_fmt", "yuv420p"), ("-b:a", "160k"),
        frozenset({"h264"}), frozenset({"aac", "mp3"}),
        ("-movflags", "+faststart"),
    ),
    VideoTarget(
        "WebM", "libvpx-vp9", "libopus",
        ("-crf", "32", "-b:v", "0", "-row-mt", "1", "-pix_fmt", "yuv420p"), ("-b:a", "128k"),
        frozenset({"vp8", "vp9", "av1"}), frozenset({"opus", "vorbis"}),
    ),
]  # fmt: skip


@functools.cache
def _encoders(ffmpeg: str) -> frozenset[str]:
    try:
        out = subprocess.run(
            [ffmpeg, "-hide_banner", "-encoders"],
            capture_output=True, text=True, timeout=30, check=False,
        ).stdout  # fmt: skip
    except (OSError, subprocess.SubprocessError):
        return frozenset()
    names = set()
    for line in out.splitlines():
        parts = line.split()
        if len(parts) >= 2 and len(parts[0]) == 6 and parts[0][0] in "VAS":
            names.add(parts[1])
    return frozenset(names)


def video_targets(ffmpeg: str | None) -> tuple[VideoTarget, ...]:
    """Video formats this computer's ffmpeg can write (none without ffmpeg)."""
    if not ffmpeg:
        return ()
    have = _encoders(ffmpeg)
    return tuple(t for t in VIDEO_WRITERS if t.video in have and t.audio in have)
