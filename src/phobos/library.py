"""The media library: importing, derived images, deletion and re-indexing.

Files are never modified. Importing copies a file into
``<library_dir>/YYYY/MM/YYYYMMDD_HHMMSS_<sha8>.<ext>``; duplicates (same
SHA-256) are detected and skipped no matter what their name is. Editing a photo
writes a new file next to it (the original is only trashed if asked to).
"""

from __future__ import annotations

import contextlib
import hashlib
import json
import logging
import multiprocessing
import os
import shutil
import sqlite3
import subprocess
import threading
import time
import uuid
from collections.abc import Callable, Iterator
from concurrent.futures import Future, ProcessPoolExecutor, wait
from concurrent.futures.process import BrokenProcessPool
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from PIL import Image, ImageOps

from phobos import analysis, archives, db, detect, formats, places, repo, thumbs
from phobos.config import Settings
from phobos.metadata import extract_metadata, local_tz
from phobos.paths import iter_media_files, library_rel_path, media_kind, mime_type

log = logging.getLogger(__name__)

CHUNK = 1024 * 1024


def sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while chunk := fh.read(CHUNK):
            h.update(chunk)
    return h.hexdigest()


# Formats an edited photo is saved back in; anything else (HEIC, AVIF...) becomes JPEG.
EDIT_FORMATS = {".jpg": "JPEG", ".jpeg": "JPEG", ".png": "PNG", ".webp": "WEBP",
                ".tif": "TIFF", ".tiff": "TIFF", ".bmp": "BMP"}  # fmt: skip
EXIF_ORIENTATION = 0x0112


class EditError(ValueError):
    """An edit that can't be done (shown to the user as is)."""


def _render_edit(
    src: Path, box: tuple[float, float, float, float], turn: repo.Turn
) -> tuple[Image.Image, str, str, dict[str, Any]]:
    """The edited upright image (turned, then cropped) plus the format, extension and save
    options to write it with."""
    left, top, right, bottom = box
    with Image.open(src) as im:
        exif = im.getexif()
        icc = im.info.get("icc_profile")
        img = ImageOps.exif_transpose(im)
    quarter = {90: Image.Transpose.ROTATE_270, 180: Image.Transpose.ROTATE_180,
               270: Image.Transpose.ROTATE_90}.get(turn.rotate % 360)  # fmt: skip
    if quarter is not None:
        img = img.transpose(quarter)
    if turn.flip:
        img = ImageOps.mirror(img)
    if turn.angle:
        # PIL turns counter-clockwise; the canvas keeps its size (corners outside are lost).
        img = img.rotate(-turn.angle, resample=Image.Resampling.BICUBIC, expand=False)
    w, h = img.size
    px = (round(left * w), round(top * h), round(right * w), round(bottom * h))
    if px[2] - px[0] < 8 or px[3] - px[1] < 8:
        raise EditError("The crop area is too small.")
    if px == (0, 0, w, h) and turn.identity:
        raise EditError("Nothing to change: the crop covers the whole picture.")
    out = img.crop(px) if px != (0, 0, w, h) else img

    ext = src.suffix.lower()
    fmt = EDIT_FORMATS.get(ext)
    out_ext = ext if fmt else ".jpg"
    fmt = fmt or "JPEG"
    if fmt == "JPEG" and out.mode not in ("RGB", "L"):
        out = out.convert("RGB")
    exif.pop(EXIF_ORIENTATION, None)  # the pixels are upright now
    kwargs: dict[str, Any] = {}
    if fmt in ("JPEG", "PNG", "WEBP"):
        kwargs["exif"] = exif.tobytes()
    if icc and fmt in ("JPEG", "PNG", "WEBP", "TIFF"):
        kwargs["icc_profile"] = icc
    if fmt in ("JPEG", "WEBP"):
        kwargs["quality"] = 95
    return out, fmt, out_ext, kwargs


# How long one video may take to convert before giving up (seconds).
CONVERT_TIMEOUT = 6 * 3600
# Quality for lossy photo formats when converting (Pillow's 0-100 scale).
CONVERT_QUALITY = {"JPEG": 92, "WEBP": 90, "AVIF": 80, "HEIF": 85}
# Formats that can carry EXIF (date, camera, GPS) in Pillow.
EXIF_FORMATS = {"JPEG", "PNG", "WEBP", "AVIF", "HEIF"}


def _convert_image(src: Path, dst: Path, target: str) -> None:
    """Write the photo at ``src`` to ``dst`` in another format (``target``, e.g. "WebP"),
    upright and keeping its EXIF (date, camera, GPS) and colour profile."""
    pil = formats.IMAGE_WRITERS[target]
    with Image.open(src) as im:
        exif = im.getexif()
        icc = im.info.get("icc_profile")
        kwargs: dict[str, Any] = {}
        if icc:
            kwargs["icc_profile"] = icc
        if pil in CONVERT_QUALITY:
            kwargs["quality"] = CONVERT_QUALITY[pil]
        if getattr(im, "n_frames", 1) > 1:
            if target not in formats.ANIMATED:
                raise EditError(
                    f"It's animated, and {target} would keep only its first frame: "
                    "convert it to WebP or PNG instead."
                )
            im.save(dst, pil, save_all=True, loop=im.info.get("loop", 0), **kwargs)
            return
        img = ImageOps.exif_transpose(im)
    has_alpha = img.mode in ("RGBA", "LA", "PA") or "transparency" in img.info
    if pil == "JPEG":
        if has_alpha:  # JPEG has no transparency: put it on white
            rgba = img.convert("RGBA")
            img = Image.new("RGB", rgba.size, "white")
            img.paste(rgba, mask=rgba.getchannel("A"))
        elif img.mode not in ("RGB", "L"):
            img = img.convert("RGB")
    elif img.mode not in ("RGB", "RGBA", "L", "LA") or (
        pil in ("AVIF", "HEIF") and img.mode[0] == "L"
    ):
        img = img.convert("RGBA" if has_alpha else "RGB")
    exif.pop(EXIF_ORIENTATION, None)  # the pixels are upright now
    if pil in EXIF_FORMATS and len(exif):
        kwargs["exif"] = exif.tobytes()
    img.save(dst, pil, **kwargs)


PLACE_ATTEMPTS = 5  # tries, 0.1 s apart, to give a new file its name in the library


@dataclass
class ConvertResult:
    status: str  # converted | skipped
    media_id: int | None  # the converted copy (or, when skipped, the item itself)
    size_before: int = 0
    size_after: int = 0
    message: str = ""


@dataclass
class ImportResult:
    status: str  # imported | duplicate | skipped | error
    name: str
    media_id: int | None = None
    message: str = ""

    def as_dict(self) -> dict[str, Any]:
        return {"status": self.status, "name": self.name, "media_id": self.media_id,
                "message": self.message}  # fmt: skip


def analyse_path(path: Path) -> dict[str, Any]:
    """What the analysis finds in one image, as ``repo.save_analysis`` takes it. Only reads
    the file, so it can run in a worker process."""
    try:
        result = analysis.analyze_image(path)
    except FileNotFoundError:
        return {"error": "the file is missing from the library folder"}
    except Exception as exc:
        return {"error": str(exc) or exc.__class__.__name__}
    return {"crop": result.crop, "mean": result.mean, "stddev": result.stddev,
            "screens": result.screens, "post": result.post}  # fmt: skip


def _analyse_alone(path: Path) -> dict[str, Any]:
    """``analyse_path`` in a worker process of its own, in case it crashes the process."""
    with ProcessPoolExecutor(1, mp_context=multiprocessing.get_context("spawn")) as pool:
        try:
            return pool.submit(analyse_path, path).result()
        except BrokenProcessPool:
            return {"error": "Phobos crashed while reading this file"}


class Library:
    def __init__(self, settings: Settings):
        self.settings = settings
        settings.ensure_dirs()
        db.init_db(settings.db_path)
        self._cache_lock = threading.Lock()
        self._rendering: dict[tuple[str, str], threading.Lock] = {}
        self._analysis_lock = threading.Lock()  # one batch of checks at a time
        self._analysis_pool: ProcessPoolExecutor | None = None
        self._analysis_pool_size = 0

    def close(self) -> None:
        """Stop the worker processes that check photos (started when first needed)."""
        with self._analysis_lock:
            self._drop_analysis_pool()

    # ------------------------------------------------------------------ connections

    def connect(self) -> sqlite3.Connection:
        return db.connect(self.settings.db_path)

    @contextmanager
    def conn(self) -> Iterator[sqlite3.Connection]:
        conn = self.connect()
        try:
            yield conn
        finally:
            conn.close()

    # ------------------------------------------------------------------ paths

    def original_path(self, item: dict[str, Any]) -> Path:
        path = (self.settings.library_dir / item["rel_path"]).resolve()
        if not path.is_relative_to(self.settings.library_dir):
            raise ValueError("path escapes the library")
        return path

    def _cache(self, variant: str, sha256: str) -> Path:
        return thumbs.cache_path(self.settings.cache_dir, variant, sha256)

    # ------------------------------------------------------------------ importing

    def import_file(
        self,
        src: Path,
        *,
        original_name: str | None = None,
        fallback_time: datetime | None = None,
        move: bool = False,
        in_place: bool = False,
    ) -> ImportResult:
        """Import one file.

        ``move`` moves instead of copying (used for browser uploads, which are
        already a private temp copy). ``in_place`` indexes a file that already
        lives inside ``library_dir`` without touching it (used by rescan).
        """
        name = original_name or src.name
        kind = media_kind(name) or media_kind(src)
        if kind is None:
            return ImportResult("skipped", name, message="unsupported file type")
        try:
            sha = sha256_file(src)
            with self.conn() as conn:
                existing = repo.find_by_sha(conn, sha)
            if existing:
                return ImportResult("duplicate", name, existing["id"], existing["rel_path"])

            meta = extract_metadata(
                src, kind, original_name=name, fallback_time=fallback_time,
                ffprobe=self.settings.ffprobe, tz_name=self.settings.timezone,
            )  # fmt: skip
            ext = Path(name).suffix or src.suffix
            if in_place:
                rel = src.resolve().relative_to(self.settings.library_dir).as_posix()
                dest = src
            else:
                rel = library_rel_path(meta.taken_at, sha, ext)
                dest = self.settings.library_dir / rel
                self._place(src, dest, move=move)

            record = {
                "sha256": sha, "kind": kind, "rel_path": rel, "original_name": name,
                "mime": mime_type(f"x{ext}"), "size": dest.stat().st_size,
                "width": meta.width, "height": meta.height, "duration": meta.duration,
                "taken_at": meta.taken_at.isoformat(), "taken_at_source": meta.taken_at_source,
                "camera_make": meta.camera_make, "camera_model": meta.camera_model,
                "latitude": meta.latitude, "longitude": meta.longitude,
                **self._place_fields(meta.latitude, meta.longitude),
                "imported_at": repo.now_iso(),
            }  # fmt: skip
            try:
                with self.conn() as conn:
                    media_id = repo.insert_media(conn, record)
            except sqlite3.IntegrityError:
                # Lost a race against a concurrent import of the same content.
                with self.conn() as conn:
                    winner = repo.find_by_sha(conn, sha)
                if winner is None:
                    raise
                if not in_place and winner["rel_path"] != rel:
                    dest.unlink(missing_ok=True)
                return ImportResult("duplicate", name, winner["id"], winner["rel_path"])
        except Exception as exc:
            log.exception("import failed for %s", src)
            return ImportResult("error", name, message=str(exc) or exc.__class__.__name__)

        record["id"] = media_id
        try:
            self.ensure_thumb(record)
        except Exception as exc:  # the item is imported; the thumb is retried lazily
            log.warning("thumbnail failed for %s: %s", rel, exc)
        return ImportResult("imported", name, media_id, rel)

    @staticmethod
    def _place(src: Path, dest: Path, *, move: bool) -> None:
        dest.parent.mkdir(parents=True, exist_ok=True)
        size = src.stat().st_size

        def there() -> bool:  # same date + hash prefix + size: the same file
            return dest.exists() and dest.stat().st_size == size

        if there():
            return  # e.g. after a DB loss
        tmp = dest.with_name(f".{dest.name}.{uuid.uuid4().hex[:8]}.part")
        try:
            if move:
                shutil.move(src, tmp)
            else:
                shutil.copy2(src, tmp)
            for attempt in range(PLACE_ATTEMPTS):
                try:
                    tmp.replace(dest)
                    return
                except PermissionError:
                    # Windows refuses while another import places the same photo, or for a
                    # moment while an antivirus reads a new file.
                    if there():
                        return
                    if attempt == PLACE_ATTEMPTS - 1:
                        raise
                    time.sleep(0.1)
        finally:
            tmp.unlink(missing_ok=True)

    def iter_import_candidates(self, root: Path, recursive: bool = True) -> Iterator[Path]:
        """Photos, videos and zip files to import from ``root`` (a folder or one file)."""
        # The library has its own way in (rescan), and the cache is full of thumbnails.
        skip = (self.settings.library_dir, self.settings.data_dir)
        return iter_media_files(root, recursive=recursive, skip=skip, archives=True)

    def zip_scratch(self) -> Path:
        """Where zips uploaded from the browser wait to be unpacked."""
        folder = self.settings.incoming_dir / "zips"
        folder.mkdir(exist_ok=True)
        return folder

    def clear_zip_scratch(self) -> int:
        """Delete zips and unpacked photos left behind by a crash (call before any job runs)."""
        scratch = self.settings.incoming_dir
        leftovers = [*scratch.glob("zip-*"), *scratch.glob("zips/*")]
        for p in leftovers:
            p.unlink(missing_ok=True)
        return len(leftovers)

    def import_member(self, zips: archives.ZipCache, member: archives.Member) -> ImportResult:
        """Import one photo or video from inside a zip file (see :mod:`phobos.archives`)."""
        try:
            with zips.open_member(member) as src, archives.extracted(
                src, member, self.settings.incoming_dir,
                also_needs_room=(self.settings.library_dir,),
            ) as tmp:  # fmt: skip
                result = self.import_file(
                    tmp, original_name=member.name, fallback_time=member.modified, move=True
                )
        except (archives.ArchiveError, OSError, EOFError, NotImplementedError, RuntimeError,
                ValueError) as exc:  # fmt: skip
            log.warning("could not unpack %s: %s", member.source, exc)
            return ImportResult("error", member.label, message=str(exc) or type(exc).__name__)
        result.name = member.label
        return result

    def iter_unindexed(self) -> tuple[list[Path], list[dict[str, Any]]]:
        """Files in the library missing from the DB, and DB rows whose file is gone."""
        root = self.settings.library_dir
        with self.conn() as conn:
            known = repo.all_rel_paths(conn)
            rows = [dict(r) for r in conn.execute("SELECT id, rel_path FROM media")]
        new = [
            p
            for p in iter_media_files(root, recursive=True, skip=(self.settings.data_dir,))
            if p.relative_to(root).as_posix() not in known
        ]
        missing = [r for r in rows if not (root / r["rel_path"]).exists()]
        return new, missing

    # ------------------------------------------------------------------ places

    @staticmethod
    def _place_fields(lat: float | None, lon: float | None) -> dict[str, Any]:
        """Columns naming where a photo was taken, looked up offline from its GPS position."""
        if lat is None or lon is None:
            return {}
        try:
            place = places.lookup(lat, lon)
        except Exception as exc:  # a broken gazetteer must never block an import
            log.warning("place lookup failed for %s, %s: %s", lat, lon, exc)
            return {}
        return {**(place.as_dict() if place else {}), "place_source": "gps"}

    def fill_places(self, batch: int = 500, should_stop: Callable[[], bool] = lambda: False) -> int:
        """Name the places of items with GPS that were imported before places existed."""
        done = 0
        while not should_stop():
            with self.conn() as conn:
                rows = repo.pending_places(conn, batch)
                if not rows:
                    break
                with db.transaction(conn):
                    for r in rows:
                        fields = self._place_fields(r["latitude"], r["longitude"])
                        place = {k: fields.get(k, "") for k in ("city", "region", "country")}
                        # Marked as looked up even when there's no town nearby (or it failed).
                        repo.set_place(conn, [r["id"]], place, "gps")
            done += len(rows)
        if done:
            log.info("named the places of %d item(s) from their GPS position", done)
        return done

    def reset_place(self, conn: sqlite3.Connection, ids: list[int]) -> int:
        """Forget typed-in places: back to the GPS place, or none without GPS."""
        n = 0
        for i in ids:
            row = conn.execute(
                "SELECT latitude, longitude FROM media WHERE id = ?", (i,)
            ).fetchone()
            if row is None:
                continue
            fields = self._place_fields(row["latitude"], row["longitude"])
            place = {k: fields.get(k, "") for k in ("city", "region", "country")}
            n += repo.set_place(conn, [i], place, fields.get("place_source"))
        return n

    # ------------------------------------------------------------------ derived images

    @contextmanager
    def _render_lock(self, variant: str, sha: str) -> Iterator[None]:
        """Serialise rendering of one image so concurrent requests don't duplicate work."""
        key = (variant, sha)
        with self._cache_lock:
            lock = self._rendering.setdefault(key, threading.Lock())
        with lock:
            yield
        with self._cache_lock:
            self._rendering.pop(key, None)

    def ensure_thumb(self, item: dict[str, Any]) -> Path | None:
        dst = self._cache("thumbs", item["sha256"])
        if dst.exists():
            return dst
        if item["kind"] == "video" and not self.settings.ffmpeg:
            return None
        with self._render_lock("thumbs", item["sha256"]):
            if not dst.exists():
                src = self.original_path(item)
                size = self.settings.thumb_size
                if item["kind"] == "video":
                    assert self.settings.ffmpeg
                    thumbs.make_video_thumb(src, dst, size, self.settings.ffmpeg, item["duration"])
                else:
                    thumbs.make_image_thumb(src, dst, size)
        return dst

    def ensure_preview(self, item: dict[str, Any]) -> Path:
        """Display-size image for the viewer (browsers can't show HEIC/TIFF)."""
        src = self.original_path(item)
        if src.suffix.lower() in thumbs.PASSTHROUGH_PREVIEW_EXTS:
            return src
        dst = self._cache("previews", item["sha256"])
        if not dst.exists():
            with self._render_lock("previews", item["sha256"]):
                if not dst.exists():
                    thumbs.make_image_preview(src, dst, self.settings.preview_size)
        return dst

    # ------------------------------------------------------------------ analysis

    def analyze(self, item: dict[str, Any]) -> dict[str, Any] | None:
        """Analyse one image (cached until its content changes)."""
        with self.conn() as conn:
            cached = repo.get_analysis(conn, item, analysis.VERSION)
        if cached is not None or item["kind"] != "image":
            return cached
        fields = self._analyse_file(item)
        with self.conn() as conn:
            repo.save_analysis(conn, item, analysis.VERSION, **fields)
            return repo.get_analysis(conn, item, analysis.VERSION)

    def _analyse_file(self, item: dict[str, Any]) -> dict[str, Any]:
        """What the analysis finds in one image, checked in this process."""
        return analyse_path(self.original_path(item))

    def analyze_pending(self, budget_s: float = 1.5, batch: int | None = None) -> dict[str, int]:
        """Analyse not-yet-analysed images for about ``budget_s`` seconds.

        With ``analysis_workers`` above 1, that many photos are checked at once, each in a
        worker process of its own: part of the checks is plain Python, which threads
        couldn't run side by side."""
        # One connection for the whole batch: opening one per photo costs more than
        # checking the photo.
        with self._analysis_lock, self.conn() as conn:
            deadline = time.monotonic() + budget_s
            workers = max(1, self.settings.analysis_workers)
            items = repo.pending_analysis(conn, analysis.VERSION, batch or workers * 25)
            done = 0

            def save(item: dict[str, Any], fields: dict[str, Any]) -> None:
                nonlocal done
                repo.save_analysis(conn, item, analysis.VERSION, **fields)
                done += 1

            if workers == 1:
                self._drop_analysis_pool()
                for item in items:
                    if done and time.monotonic() > deadline:
                        break
                    save(item, self._analyse_file(item))
            else:
                self._analyse_in_workers(items, workers, deadline, save)
            return {
                "analyzed": done,
                "remaining": repo.count_pending_analysis(conn, analysis.VERSION),
            }

    def _analyse_in_workers(
        self,
        items: list[dict[str, Any]],
        workers: int,
        deadline: float,
        save: Callable[[dict[str, Any], dict[str, Any]], None],
    ) -> None:
        pool = self._worker_pool(workers)
        todo = iter(items)
        running: dict[Future[dict[str, Any]], dict[str, Any]] = {}
        crashed: list[dict[str, Any]] = []
        started = False
        while True:
            # Keep every worker busy until the time is up, then let them finish.
            while len(running) < workers * 2 and (not started or time.monotonic() <= deadline):
                item = next(todo, None)
                if item is None:
                    break
                running[pool.submit(analyse_path, self.original_path(item))] = item
                started = True
            if not running:
                break
            finished, _ = wait(running, return_when="FIRST_COMPLETED")
            for future in finished:
                item = running.pop(future)
                try:
                    save(item, future.result())
                except BrokenProcessPool:
                    crashed.append(item)
            if crashed:  # a worker died: the pool is no good any more
                crashed += running.values()
                break
        if crashed:
            self._drop_analysis_pool()
            # One of them crashed the worker (a photo that crashes the decoder, say): check
            # each on its own, so only that one is marked and the others get their result.
            for item in crashed:
                save(item, _analyse_alone(self.original_path(item)))

    def _worker_pool(self, workers: int) -> ProcessPoolExecutor:
        """The worker processes for checking photos, kept between batches."""
        pool = self._analysis_pool
        if pool is None or self._analysis_pool_size != workers:
            self._drop_analysis_pool()
            # spawn: a fork of the web server (threads, open database) isn't safe.
            pool = ProcessPoolExecutor(workers, mp_context=multiprocessing.get_context("spawn"))
            self._analysis_pool, self._analysis_pool_size = pool, workers
        return pool

    def _drop_analysis_pool(self) -> None:
        if self._analysis_pool is not None:
            self._analysis_pool.shutdown(wait=True, cancel_futures=True)
            self._analysis_pool = None

    # ------------------------------------------------------------------ detection

    def detect(self, item: dict[str, Any], kind: str = "faces") -> list[detect.Detection]:
        """Ask the detection server set up for ``kind`` what is in a photo, and where.
        Raises :class:`detect.DetectionError` (shown to the user as is)."""
        url = self.settings.detectors.get(kind)
        if not url:
            raise detect.DetectionError(
                f"No {kind} detector is set up: add detectors: {{{kind}: <url>}} to the config."
            )
        if item["kind"] != "image":
            raise detect.DetectionError("Only photos can be looked at.")
        timeout = self.settings.detector_timeout
        try:
            if self.settings.detector_sends_path(kind):
                path, size = self.detection_file(item)
                return detect.detect_path(url, path, size, kind, timeout=timeout)
            path = self.ensure_preview(item)  # upright, and readable even when HEIC
        except FileNotFoundError as exc:
            raise detect.DetectionError("The file is missing from the library folder.") from exc
        except OSError as exc:
            raise detect.DetectionError(f"Couldn't read the photo: {exc}") from exc
        return detect.detect(url, path, kind, long_side=self.settings.preview_size, timeout=timeout)

    def detection_file(self, item: dict[str, Any]) -> tuple[Path, tuple[int, int]]:
        """A file a local detection server can read for this photo, and its size: the
        original when it's upright and in a common format, else the upright preview."""
        original = self.original_path(item)
        size = detect.as_is(original)
        if size is not None:
            return original, size
        preview = self.ensure_preview(item)
        with Image.open(preview) as im:
            return preview, im.size

    def tag_faces(self, item: dict[str, Any]) -> int:
        """Find the faces in a photo and tag the ones nobody has marked yet as "Unknown".
        Returns how many were added."""
        found = self.detect(item, "faces")
        with self.conn() as conn:
            return repo.add_found_faces(conn, item, [(d.box, d.score) for d in found])

    # ------------------------------------------------------------------ editing

    def crop(
        self,
        item: dict[str, Any],
        box: tuple[float, float, float, float],
        *,
        replace: bool,
        turn: repo.Turn | None = None,
        reason: str | None = None,
    ) -> int:
        """Save an edited (turned and/or cropped) copy of a photo and return its id.

        ``turn`` rotates and flips the upright picture first (see :class:`repo.Turn`); ``box``
        is then (left, top, right, bottom) as fractions of the turned picture.
        The copy gets the original's date, description, favorite, tags and albums.
        With ``replace`` the original goes to the trash (restorable until emptied), noting
        ``reason`` (the Clean up category the edit came from, if any) and the copy's size.
        """
        if item["kind"] != "image":
            raise EditError("Only photos can be edited.")
        if item["deleted_at"]:
            raise EditError("Restore this photo from the trash before editing it.")
        src = self.original_path(item)
        ext = src.suffix.lower()
        if ext == ".gif":
            raise EditError("GIFs can't be edited yet.")
        left, top, right, bottom = box
        if not (0 <= left < right <= 1 and 0 <= top < bottom <= 1):
            raise EditError("The crop area is outside the picture.")
        if not src.exists():
            raise EditError("The original file is missing from the library folder.")

        turn = turn or repo.Turn()
        out, fmt, out_ext, kwargs = _render_edit(src, box, turn)
        suffix = "_cropped" if turn.identity else "_edited"
        name = f"{Path(item['original_name']).stem}{suffix}{out_ext}"
        tmp = self.settings.incoming_dir / f"{uuid.uuid4().hex}{out_ext}"
        try:
            out.save(tmp, fmt, **kwargs)
            result = self.import_file(
                tmp, original_name=name, move=True,
                fallback_time=datetime.fromisoformat(item["taken_at"]),
            )  # fmt: skip
        finally:
            tmp.unlink(missing_ok=True)
        if result.status not in ("imported", "duplicate") or result.media_id is None:
            raise EditError(f"Couldn't save the edited photo: {result.message or result.status}")

        with self.conn() as conn:
            if result.status == "imported":
                repo.copy_media_details(
                    conn,
                    item["id"],
                    result.media_id,
                    take_over_covers=replace,
                    crop=box,
                    turn=turn,
                    size=(item["width"] or 1, item["height"] or 1),
                )
            if replace:
                # A duplicate of a photo already in the library takes no extra space.
                added = 0
                if result.status == "imported":
                    added = repo.get_media(conn, result.media_id)["size"]  # type: ignore[index]
                repo.trash(conn, [item["id"]], reason=reason, replacement_size=added)
        log.info("edited %s -> media %s%s", item["rel_path"], result.media_id,
                 " (original trashed)" if replace else "")  # fmt: skip
        return result.media_id

    # ------------------------------------------------------------------ converting

    def convert(self, item: dict[str, Any], target: str) -> ConvertResult:
        """Save a copy of a photo or video in another format (``target``, e.g. "WebP" or
        "MP4") and move the original to the trash. The copy gets the original's date,
        description, favorite, place, tags, people and albums (and its cover spots).
        Already in that format: skipped. Raises :class:`EditError` (shown as is)."""
        fmt = formats.find(target)
        if fmt is None:
            raise EditError(f"Phobos doesn't know the {target} format.")
        if item["deleted_at"]:
            raise EditError("Restore it from the trash before converting it.")
        if item["kind"] != fmt.kind:
            what = "photo" if fmt.kind == "image" else "video"
            raise EditError(f"{fmt.name} is a {what} format.")
        src = self.original_path(item)
        current = formats.format_of(src)
        if current is not None and current.name == fmt.name:
            return ConvertResult("skipped", item["id"], message=f"already {fmt.name}")
        if not src.exists():
            raise EditError("The original file is missing from the library folder.")

        ext = fmt.exts[0]
        tmp = self.settings.incoming_dir / f"{uuid.uuid4().hex}{ext}"
        try:
            if fmt.kind == "image":
                if fmt.name not in formats.image_targets():
                    raise EditError(f"This computer can't write {fmt.name} photos.")
                _convert_image(src, tmp, fmt.name)
            else:
                self._convert_video(src, tmp, fmt.name)
            result = self.import_file(
                tmp, original_name=f"{Path(item['original_name']).stem}{ext}", move=True,
                fallback_time=datetime.fromisoformat(item["taken_at"]),
            )  # fmt: skip
        except EditError:
            raise
        except Exception as exc:
            raise EditError(f"Couldn't convert it: {exc}") from exc
        finally:
            tmp.unlink(missing_ok=True)
        if result.status not in ("imported", "duplicate") or result.media_id is None:
            raise EditError(f"Couldn't save the converted copy: {result.message or result.status}")

        with self.conn() as conn:
            if result.status == "imported":
                repo.copy_media_details(conn, item["id"], result.media_id, take_over_covers=True)
            else:  # converted before: bring that copy back if it was trashed
                repo.restore(conn, [result.media_id])
            after = repo.get_media(conn, result.media_id)["size"]  # type: ignore[index]
            # Counts as heuristics savings (net of the new copy) once the trash is emptied.
            repo.trash(conn, [item["id"]], reason=repo.CONVERT, replacement_size=after)
        log.info("converted %s to %s -> media %s (original trashed)", item["rel_path"],
                 fmt.name, result.media_id)  # fmt: skip
        return ConvertResult("converted", result.media_id, item["size"], after)

    def _convert_video(self, src: Path, dst: Path, target: str) -> None:
        """Re-encode (or, when its streams already fit, just repackage) a video with ffmpeg."""
        ffmpeg = self.settings.ffmpeg
        writer = next((t for t in formats.video_targets(ffmpeg) if t.name == target), None)
        if not ffmpeg or writer is None:
            raise EditError(
                f"Converting videos to {target} needs ffmpeg with the {target} encoders "
                "(sudo apt install ffmpeg)."
            )
        video, audio = self._codecs(src)
        cmd = [ffmpeg, "-v", "error", "-nostdin", "-y", "-i", str(src),
               "-map", "0:v:0", "-map", "0:a:0?", "-map_metadata", "0", "-sn", "-dn"]  # fmt: skip
        if video in writer.copy_video and (audio is None or audio in writer.copy_audio):
            cmd += ["-c", "copy"]  # same streams, new box: fast and lossless
        else:
            cmd += ["-c:v", writer.video, *writer.video_args,
                    "-vf", "scale=trunc(iw/2)*2:trunc(ih/2)*2",  # encoders want even sizes
                    "-c:a", writer.audio, *writer.audio_args]  # fmt: skip
        cmd += [*writer.extra, str(dst)]
        proc = subprocess.run(cmd, capture_output=True, timeout=CONVERT_TIMEOUT, check=False)
        if proc.returncode != 0 or not dst.exists() or not dst.stat().st_size:
            detail = proc.stderr.decode("utf-8", "replace").strip().splitlines()[-1:] or [""]
            raise EditError(f"ffmpeg couldn't convert it: {detail[0]}")

    def _codecs(self, src: Path) -> tuple[str | None, str | None]:
        """The codecs of a video's first video and audio streams (None when unknown)."""
        if not self.settings.ffprobe:
            return None, None
        try:
            proc = subprocess.run(
                [self.settings.ffprobe, "-v", "error", "-of", "json", "-show_streams", str(src)],
                capture_output=True, check=True, timeout=60,
            )  # fmt: skip
            streams = json.loads(proc.stdout or b"{}").get("streams", [])
        except (OSError, subprocess.SubprocessError, ValueError):
            return None, None

        def first(kind: str) -> str | None:
            s = next((s for s in streams if s.get("codec_type") == kind), None)
            return s.get("codec_name") if s else None

        return first("video"), first("audio")

    # ------------------------------------------------------------------ deletion

    def purge(self, ids: list[int] | None = None) -> int:
        """Permanently delete trashed items (all of them when ``ids`` is None). Those another
        program has open stay in the trash: Windows doesn't delete such files."""
        with self.conn() as conn:
            items = repo.trashed(conn, ids)
        root = self.settings.library_dir
        missing = []  # already gone from disk: deleting them frees nothing
        deleted = []
        for item in items:
            path = self.original_path(item)
            try:
                path.unlink()
            except FileNotFoundError:
                missing.append(item["id"])
            except PermissionError as exc:
                log.warning("could not delete %s: %s", item["rel_path"], exc)
                continue
            deleted.append(item["id"])
            for variant in ("thumbs", "previews"):
                with contextlib.suppress(PermissionError):  # being read, on Windows
                    self._cache(variant, item["sha256"]).unlink(missing_ok=True)
            # Tidy up emptied YYYY/MM folders, never going above the library root.
            parent = path.parent
            while parent != root and parent.is_relative_to(root):
                try:
                    parent.rmdir()
                except OSError:
                    break
                parent = parent.parent
        with self.conn() as conn, db.transaction(conn):
            repo.record_freed(conn, deleted, missing)
            repo.delete_rows(conn, deleted)
        return len(deleted)

    # ------------------------------------------------------------------ uploads

    def import_upload(
        self, write: Callable[[Path], None], filename: str, last_modified_ms: int | None
    ) -> ImportResult:
        """Import a browser upload; ``write`` streams the body into the given temp path."""
        name = Path(filename).name or "upload"
        if media_kind(name) is None:
            return ImportResult("skipped", name, message="unsupported file type")
        tmp = self.settings.incoming_dir / f"{uuid.uuid4().hex}{Path(name).suffix.lower()}"
        try:
            write(tmp)
            fallback = None
            if last_modified_ms:
                ts = last_modified_ms / 1000
                os.utime(tmp, (ts, ts))
                tz = local_tz(self.settings.timezone)
                fallback = datetime.fromtimestamp(ts, tz).replace(tzinfo=None)
            return self.import_file(tmp, original_name=name, fallback_time=fallback, move=True)
        finally:
            tmp.unlink(missing_ok=True)
