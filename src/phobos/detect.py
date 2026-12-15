"""Ask a detection server what is in a photo, and where (faces first).

Phobos does no detection itself: a small server of your choice does (one built on
RetinaFace, InsightFace, OpenCV, face_recognition...), set per kind in the config::

    detectors:
      faces: http://127.0.0.1:8010/detect

The protocol is deliberately plain so any such server is easy to wrap:

Request
    ``POST <url>`` as ``multipart/form-data`` with two fields: ``image``, the upright
    photo as a JPEG (EXIF rotation already applied, long side at most ``preview_size``),
    and ``kind``, what to look for (``faces``).

Response
    JSON, either ``{"detections": [...]}`` or the bare list. Each detection is::

        {"box": [left, top, right, bottom], "score": 0.98, "label": "face"}

    with the box in pixels of the JPEG that was sent; ``{"x", "y", "w", "h"}`` (also
    pixels) works too. ``score`` (0-1) and ``label`` are optional.

Request by path (``detector_input: path``, or ``auto`` with a local server)
    For a server on this computer, Phobos can skip sending the picture: ``POST <url>``
    with JSON ``{"kind": "faces", "path": "/abs/file.jpg", "width": W, "height": H}``.
    The file is upright and in a common format (JPEG, PNG, WebP, BMP or GIF): the
    original when it already is, else Phobos' cached upright preview (a WebP).
    ``width`` and ``height`` are its size in pixels; the answer is the same as above,
    with boxes in pixels of that file.

What comes back to Phobos is a list of :class:`Detection` with the box as fractions
(0-1) of the upright picture, the way face boxes are stored.
"""

from __future__ import annotations

import io
import json
import uuid
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any
from urllib import error, request

from PIL import Image, ImageOps

from phobos import metadata as _metadata  # noqa: F401  (registers the HEIF opener)

# Boxes smaller than this share of the picture's width or height are dropped as noise.
MIN_SIDE = 0.01
MAX_RESPONSE = 4 * 1024 * 1024
DEFAULT_LABELS = {"faces": "face"}


class DetectionError(RuntimeError):
    """The detector couldn't be used for this photo (shown to the user as is)."""


class DetectorUnavailable(DetectionError):
    """The detection server can't be reached at all: no point trying the next photo."""


@dataclass(frozen=True)
class Detection:
    label: str
    score: float | None
    box: dict[str, float]  # x, y, w, h: fractions of the upright picture

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)


def encode_jpeg(path: Path, long_side: int) -> tuple[bytes, tuple[int, int]]:
    """The upright picture as JPEG bytes, and its size in pixels."""
    with Image.open(path) as im:
        im.draft("RGB", (long_side, long_side))
        img = ImageOps.exif_transpose(im).convert("RGB")  # GIFs: the first frame
    img.thumbnail((long_side, long_side), Image.Resampling.LANCZOS)
    buf = io.BytesIO()
    img.save(buf, "JPEG", quality=90)
    return buf.getvalue(), img.size


def _multipart(fields: dict[str, str], image: bytes) -> tuple[bytes, str]:
    boundary = f"phobos-{uuid.uuid4().hex}"
    parts = [
        f'--{boundary}\r\nContent-Disposition: form-data; name="{name}"\r\n\r\n'.encode()
        + f"{value}\r\n".encode()
        for name, value in fields.items()
    ]
    parts.append(
        f'--{boundary}\r\nContent-Disposition: form-data; name="image"; filename="photo.jpg"\r\n'
        "Content-Type: image/jpeg\r\n\r\n".encode()
    )
    parts.extend((image, f"\r\n--{boundary}--\r\n".encode()))
    return b"".join(parts), f"multipart/form-data; boundary={boundary}"


def post(url: str, image: bytes, kind: str, timeout: float) -> Any:
    """Send one picture to the server and return its parsed JSON answer."""
    body, content_type = _multipart({"kind": kind}, image)
    return _send(url, body, content_type, kind, timeout)


def post_path(url: str, path: Path, size: tuple[int, int], kind: str, timeout: float) -> Any:
    """Tell a server on this computer which file to look at; returns its JSON answer."""
    body = json.dumps({"kind": kind, "path": str(path), "width": size[0], "height": size[1]})
    return _send(url, body.encode(), "application/json", kind, timeout)


def _send(url: str, body: bytes, content_type: str, kind: str, timeout: float) -> Any:
    req = request.Request(
        url,
        data=body,
        method="POST",
        headers={
            "Content-Type": content_type,
            "Accept": "application/json",
            "User-Agent": "phobos",
        },
    )
    try:
        with request.urlopen(req, timeout=timeout) as res:
            raw = res.read(MAX_RESPONSE + 1)
    except error.HTTPError as exc:
        detail = exc.read(500).decode("utf-8", "replace").strip()
        raise DetectionError(
            f"The {kind} detector answered {exc.code}{f': {detail}' if detail else ''}"
        ) from exc
    except (error.URLError, TimeoutError, ConnectionError) as exc:
        reason = getattr(exc, "reason", exc)
        raise DetectorUnavailable(
            f"Couldn't reach the {kind} detector at {url} ({reason})."
        ) from exc
    if len(raw) > MAX_RESPONSE:
        raise DetectionError(f"The {kind} detector sent back too much data.")
    try:
        return json.loads(raw)
    except ValueError as exc:
        raise DetectionError(f"The {kind} detector didn't answer with JSON.") from exc


def _box(raw: Any, size: tuple[int, int]) -> dict[str, float] | None:
    """A box in pixels ([l, t, r, b] or {x, y, w, h}) as fractions, clipped to the picture."""
    w, h = size
    if isinstance(raw, dict):
        left, top = float(raw["x"]), float(raw["y"])
        right, bottom = left + float(raw["w"]), top + float(raw["h"])
    elif isinstance(raw, Sequence) and not isinstance(raw, str) and len(raw) == 4:
        left, top, right, bottom = (float(v) for v in raw)
    else:
        raise ValueError("a box is [left, top, right, bottom] or {x, y, w, h}")
    x1, y1 = max(0.0, min(left, right) / w), max(0.0, min(top, bottom) / h)
    x2, y2 = min(1.0, max(left, right) / w), min(1.0, max(top, bottom) / h)
    if x2 - x1 < MIN_SIDE or y2 - y1 < MIN_SIDE:
        return None
    return {"x": x1, "y": y1, "w": x2 - x1, "h": y2 - y1}


def parse(data: Any, size: tuple[int, int], kind: str) -> list[Detection]:
    """The server's answer as detections, biggest score first."""
    items = data.get("detections") if isinstance(data, dict) else data
    if not isinstance(items, list):
        raise DetectionError(f"The {kind} detector's answer has no list of detections.")
    out = []
    for item in items:
        try:
            box = _box(item["box"], size)
            score = item.get("score")
            score = None if score is None else min(1.0, max(0.0, float(score)))
        except (KeyError, TypeError, ValueError, AttributeError) as exc:
            raise DetectionError(
                f"The {kind} detector sent a detection Phobos can't read: {exc}"
            ) from exc
        if box is not None:
            label = str(item.get("label") or DEFAULT_LABELS.get(kind, kind))
            out.append(Detection(label=label, score=score, box=box))
    return sorted(out, key=lambda d: -(d.score or 0))


def detect(url: str, path: Path, kind: str, *, long_side: int, timeout: float) -> list[Detection]:
    """What the server at ``url`` finds in the picture at ``path`` (sent as a JPEG)."""
    try:
        image, size = encode_jpeg(path, long_side)
    except OSError as exc:
        raise DetectionError(f"Couldn't read the photo: {exc}") from exc
    return parse(post(url, image, kind, timeout), size, kind)


# Formats a detection server can be expected to read straight from disk.
READABLE_FORMATS = {"JPEG", "PNG", "WEBP", "BMP", "GIF"}
EXIF_ORIENTATION = 0x0112


def as_is(path: Path) -> tuple[int, int] | None:
    """The size of a picture a server can read as it is (common format, already upright),
    or None when it needs converting first (HEIC, TIFF, a rotation in its EXIF...)."""
    with Image.open(path) as im:
        upright = im.getexif().get(EXIF_ORIENTATION, 1) in (0, 1)
        return im.size if upright and im.format in READABLE_FORMATS else None


def detect_path(
    url: str, path: Path, size: tuple[int, int], kind: str, *, timeout: float
) -> list[Detection]:
    """What the server at ``url`` (on this computer) finds in the file at ``path``, an
    upright picture of ``size`` pixels."""
    return parse(post_path(url, path, size, kind, timeout), size, kind)
