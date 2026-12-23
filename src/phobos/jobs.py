"""Background jobs (folder imports, library rescans, finding faces and converting).

Folder imports also open the ``.zip`` files they find (see :mod:`phobos.archives`);
a zip uploaded from the browser is imported the same way, as its own job.

Jobs run one at a time on a dedicated thread; each job fans files out to a
small worker pool (hashing, metadata and thumbnails are I/O- and C-bound, so
threads parallelise well). Live progress lives in memory; every run is also
written to the ``imports`` table (folder, counts, outcome, and the duplicates it
found) and to the log, so the import history survives restarts. Finding faces isn't
an import, and neither is converting: they only go to the log.
"""

from __future__ import annotations

import logging
import sqlite3
import threading
import uuid
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, as_completed
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from phobos import archives, formats, repo
from phobos.archives import Member
from phobos.detect import DetectorUnavailable
from phobos.library import EditError, ImportResult, Library
from phobos.repo import now_iso

log = logging.getLogger(__name__)

MAX_REPORTED_ERRORS = 200
SAVE_EVERY = 200  # files between progress writes to the history table
# Photos in a row the face detector can't be reached for before a job gives up.
UNREACHABLE_LIMIT = 3

JobFn = Callable[[sqlite3.Connection], None]
# A file on disk, a photo inside a zip, or an entry already refused while scanning.
Task = Path | Member | ImportResult


@dataclass
class Job:
    kind: str  # import | rescan | faces | convert | upload (a zip sent from the browser)
    path: str  # the folder or file; for uploads, a label like "Photos.zip (from the browser)"
    recursive: bool = True
    import_id: int | None = None  # row in the ``imports`` history table
    album_id: int | None = None  # imports: the album everything goes into
    album_name: str | None = None
    id: str = field(default_factory=lambda: uuid.uuid4().hex[:12])
    status: str = "queued"  # queued | scanning | running | done | failed | cancelled
    total: int = 0
    processed: int = 0
    imported: int = 0
    duplicates: int = 0
    skipped: int = 0
    failed: int = 0
    missing: int = 0
    # faces: how many were found and tagged "Unknown", in how many photos
    faces: int = 0
    with_faces: int = 0
    unknown_person_id: int | None = None
    # convert: the format, how many were converted, and their sizes before and after
    target: str | None = None
    converted: int = 0
    size_before: int = 0
    size_after: int = 0
    errors: list[dict[str, str]] = field(default_factory=list)
    message: str = ""
    created_at: str = field(default_factory=now_iso)
    finished_at: str | None = None
    cancel_requested: bool = False

    def as_dict(self) -> dict[str, Any]:
        return asdict(self)

    def record(self, result: ImportResult) -> None:
        self.processed += 1
        if result.status == "imported":
            self.imported += 1
        elif result.status == "duplicate":
            self.duplicates += 1
        elif result.status == "skipped":
            self.skipped += 1
        else:
            self.failed += 1
            if len(self.errors) < MAX_REPORTED_ERRORS:
                self.errors.append({"file": result.name, "error": result.message})


class JobManager:
    def __init__(self, library: Library, workers: int | None = None):
        self.library = library
        self.workers = workers or library.settings.import_workers
        self._jobs: dict[str, Job] = {}
        self._lock = threading.Lock()
        self._runner = ThreadPoolExecutor(max_workers=1, thread_name_prefix="phobos-job")
        self._closing = False
        self._temp_files: dict[str, Path] = {}  # job id -> file to delete when it ends

    def list(self) -> list[Job]:
        with self._lock:
            return sorted(self._jobs.values(), key=lambda j: j.created_at, reverse=True)

    def get(self, job_id: str) -> Job | None:
        return self._jobs.get(job_id)

    def active(self) -> list[Job]:
        return [j for j in self.list() if j.status in ("queued", "scanning", "running")]

    def cancel(self, job_id: str) -> Job | None:
        job = self.get(job_id)
        if job and job.status in ("queued", "scanning", "running"):
            job.cancel_requested = True
        return job

    def submit_import(
        self, path: Path, recursive: bool = True, *,
        album_id: int | None = None, new_album: str | None = None,
    ) -> Job:  # fmt: skip
        """Import a folder, a photo or video, or a zip file, optionally into an album:
        ``album_id``, or the one called ``new_album`` (created now if there is none)."""
        if not path.exists():
            raise FileNotFoundError(f"{path} does not exist")
        job = Job(kind="import", path=str(path), recursive=recursive)
        self._set_album(job, album_id, new_album)
        return self._submit(job, lambda conn: self._run_import(job, conn, path, recursive))

    def submit_uploaded_zip(self, path: Path, name: str, *, album_id: int | None = None) -> Job:
        """Import a zip received from the browser, then delete it (it is our own temp copy)."""
        job = Job(kind="upload", path=f"{name} (from the browser)")
        self._temp_files[job.id] = path
        try:
            self._set_album(job, album_id)
            return self._submit(
                job, lambda conn: self._run_import(job, conn, path, recursive=True, shown_as=name)
            )
        except BaseException:
            self._temp_files.pop(job.id, None)
            path.unlink(missing_ok=True)
            raise

    def submit_rescan(self) -> Job:
        job = Job(kind="rescan", path=str(self.library.settings.library_dir))
        return self._submit(job, lambda conn: self._run_rescan(job, conn))

    def submit_faces(self, items: list[dict[str, Any]], label: str, *, again: bool = False) -> Job:
        """Find the faces in these photos and tag them "Unknown" (photos looked at before
        are skipped unless ``again``)."""
        job = Job(kind="faces", path=label, total=len(items))
        with self.library.conn() as conn:
            job.unknown_person_id = repo.unknown_person_id(conn)
        return self._submit(
            job, lambda conn: self._run_faces(job, conn, items, again), history=False
        )

    def submit_convert(self, items: list[dict[str, Any]], target: str) -> Job:
        """Convert these photos or videos to ``target`` (e.g. "WebP"); each original goes
        to the trash once its copy is saved."""
        what = "photo" if items and items[0]["kind"] == "image" else "video"
        label = f"{len(items)} {what}{'s' * (len(items) != 1)} to {target}"
        job = Job(kind="convert", path=label, total=len(items), target=target)
        return self._submit(job, lambda conn: self._run_convert(job, items), history=False)

    def fill_places(self) -> None:
        """Name the places of older GPS-tagged items, on the job thread (after any import)."""

        def run() -> None:
            try:
                self.library.fill_places(should_stop=lambda: self._closing)
            except Exception:
                log.exception("naming places failed")

        self._runner.submit(run)

    def shutdown(self) -> None:
        self._closing = True
        for job in self.active():
            job.cancel_requested = True
        self._runner.shutdown(wait=True, cancel_futures=True)

    # ------------------------------------------------------------------ internals

    def _set_album(self, job: Job, album_id: int | None, new_album: str | None = None) -> None:
        if album_id is None and new_album is None:
            return
        with self.library.conn() as conn:
            if album_id is None:
                assert new_album is not None
                album_id = repo.find_or_create_album(conn, new_album)
            album = repo.get_album(conn, album_id)
        if album is None:
            raise LookupError("album not found")
        job.album_id, job.album_name = album_id, album["name"]

    def _submit(self, job: Job, fn: JobFn, *, history: bool = True) -> Job:
        if history:
            with self.library.conn() as conn:
                job.import_id = repo.create_import(
                    conn, job.kind, job.path, recursive=job.recursive
                )
        log.info(
            "%s #%s started: %s%s", job.kind, job.import_id, job.path,
            "" if job.recursive else " (top folder only)",
        )  # fmt: skip
        with self._lock:
            self._jobs[job.id] = job
            # Keep the last 20 finished jobs around for the UI.
            finished = [j for j in self._jobs.values() if j.finished_at]
            for old in sorted(finished, key=lambda j: j.created_at)[:-20]:
                del self._jobs[old.id]
        self._runner.submit(self._wrap, job, fn)
        return job

    def _wrap(self, job: Job, fn: JobFn) -> None:
        with self.library.conn() as conn:
            try:
                if job.cancel_requested:
                    job.status = "cancelled"
                    return
                fn(conn)
                if job.status not in ("cancelled", "failed"):
                    job.status = "done"
            except Exception as exc:
                log.exception("job %s failed", job.id)
                job.status = "failed"
                job.message = str(exc)
            finally:
                if temp := self._temp_files.pop(job.id, None):  # even if cancelled while queued
                    temp.unlink(missing_ok=True)
                job.finished_at = now_iso()
                self._save(conn, job, finished=True)
                if job.kind == "convert":
                    log.info(
                        "converting %s: %s - %d converted, %d skipped, %d failed",
                        job.status, job.path, job.converted, job.skipped, job.failed,
                    )  # fmt: skip
                elif job.kind == "faces":
                    log.info(
                        "finding faces %s: %s - %d faces in %d of %d photos, %d skipped, "
                        "%d failed", job.status, job.path, job.faces, job.with_faces,
                        job.total, job.skipped, job.failed,
                    )  # fmt: skip
                else:
                    log.info(
                        "%s #%s %s: %s - %d new, %d duplicates, %d skipped, %d failed",
                        job.kind, job.import_id, job.status, job.path,
                        job.imported, job.duplicates, job.skipped, job.failed,
                    )  # fmt: skip

    @staticmethod
    def _save(conn: sqlite3.Connection, job: Job, *, finished: bool = False) -> None:
        """Mirror the job's counters (and final status) into the history table."""
        if job.import_id is None:
            return
        fields: dict[str, Any] = {k: getattr(job, k) for k in repo.IMPORT_COUNTERS}
        if finished:
            fields.update(status=job.status, finished_at=job.finished_at)
        try:
            repo.update_import(conn, job.import_id, **fields)
        except sqlite3.Error:  # history is best effort; never fail an import over it
            log.exception("could not update import history #%s", job.import_id)

    def _record(
        self, conn: sqlite3.Connection, job: Job, source: str, result: ImportResult
    ) -> None:
        job.record(result)
        if result.status == "duplicate" and result.media_id and job.import_id is not None:
            try:
                repo.add_import_duplicate(conn, job.import_id, source, result.media_id)
            except sqlite3.Error:
                log.exception("could not record duplicate %s", source)
        if job.album_id is not None and result.media_id:
            self._add_to_album(conn, job, result)
        if job.processed % SAVE_EVERY == 0:
            self._save(conn, job)  # progress survives a crash mid-import

    @staticmethod
    def _add_to_album(conn: sqlite3.Connection, job: Job, result: ImportResult) -> None:
        assert job.album_id is not None and result.media_id
        try:
            if repo.add_import_to_album(conn, job.album_id, result.media_id):
                return
        except sqlite3.Error as exc:  # the file itself is safely imported
            log.exception("could not add %s to album #%s", result.name, job.album_id)
            if len(job.errors) < MAX_REPORTED_ERRORS:
                job.errors.append(
                    {"file": result.name, "error": f"imported, but not added to the album: {exc}"}
                )
            return
        job.message = (
            f"The album “{job.album_name}” was deleted during the import; "
            "the rest went to the library only"
        )
        log.warning("album #%s was deleted during import #%s", job.album_id, job.import_id)
        job.album_id = None

    def _process(
        self, job: Job, conn: sqlite3.Connection, tasks: list[Task], **import_kwargs: Any
    ) -> None:
        job.total = len(tasks)
        job.status = "running"
        self._save(conn, job)
        zips = archives.ZipCache()
        try:
            self._process_tasks(job, conn, tasks, zips, import_kwargs)
        finally:
            zips.close()

    def _process_tasks(
        self, job: Job, conn: sqlite3.Connection, tasks: list[Task],
        zips: archives.ZipCache, import_kwargs: dict[str, Any],
    ) -> None:  # fmt: skip
        with ThreadPoolExecutor(self.workers, thread_name_prefix="phobos-import") as pool:
            pending = iter(tasks)
            futures: dict[Future[ImportResult], str] = {}

            def submit(task: Task) -> None:
                if isinstance(task, ImportResult):
                    future: Future[ImportResult] = Future()
                    future.set_result(task)
                    futures[future] = task.name
                elif isinstance(task, Member):
                    futures[pool.submit(self.library.import_member, zips, task)] = task.source
                else:
                    future = pool.submit(self.library.import_file, task, **import_kwargs)
                    futures[future] = str(task)

            # Bounded submission so cancelling stops promptly on huge folders.
            for path in pending:
                submit(path)
                if len(futures) >= self.workers * 2:
                    break
            while futures:
                done = next(as_completed(futures))
                self._record(conn, job, futures.pop(done), done.result())
                if job.cancel_requested:
                    # Files already being imported still finish: count them (and put them
                    # in the album) too.
                    for f in [f for f in futures if not f.cancel()]:
                        self._record(conn, job, futures[f], f.result())
                    job.status = "cancelled"
                    return
                nxt = next(pending, None)
                if nxt is not None:
                    submit(nxt)

    def _run_import(
        self, job: Job, conn: sqlite3.Connection, path: Path, recursive: bool, shown_as: str = ""
    ) -> None:
        """``shown_as`` names ``path`` to the user when it is a temp file (an uploaded zip)."""
        job.status = "scanning"
        tasks: list[Task] = []
        for p in self.library.iter_import_candidates(path, recursive):
            if archives.is_archive(p):
                tasks.extend(self._scan_archive(p, shown_as if p == path else ""))
            else:
                tasks.append(p)
            job.total = len(tasks)
            if job.cancel_requested:
                job.status = "cancelled"
                return
        self._process(job, conn, tasks)

    @staticmethod
    def _scan_archive(path: Path, shown_as: str = "") -> list[Task]:
        """The photos and videos to import from a zip, plus a problem per refused entry."""
        try:
            members, refused = archives.scan(path, shown_as)
        except (archives.ArchiveError, OSError) as exc:
            log.warning("zip %s refused: %s", path, exc)
            return [ImportResult("error", shown_as or path.name, message=str(exc))]
        log.info("zip %s: %d media files, %d refused", path, len(members), len(refused))
        return [*members, *(ImportResult("error", r.label, message=r.reason) for r in refused)]

    def _run_rescan(self, job: Job, conn: sqlite3.Connection) -> None:
        job.status = "scanning"
        new, missing = self.library.iter_unindexed()
        job.missing = len(missing)
        if missing:
            job.message = f"{len(missing)} indexed file(s) are missing from disk"
            job.errors.extend(
                {"file": m["rel_path"], "error": "missing on disk"}
                for m in missing[:MAX_REPORTED_ERRORS]
            )
        self._process(job, conn, new, in_place=True)
        self.library.fill_places(should_stop=lambda: job.cancel_requested)

    def _run_faces(
        self, job: Job, conn: sqlite3.Connection, items: list[dict[str, Any]], again: bool
    ) -> None:
        job.status = "running"
        unreachable = 0
        for item in items:
            if job.cancel_requested:
                job.status = "cancelled"
                break
            if not again and repo.face_scanned(conn, item):
                job.skipped += 1
            else:
                try:
                    added = self.library.tag_faces(item)
                except DetectorUnavailable as exc:
                    unreachable += 1
                    job.failed += 1
                    if len(job.errors) < MAX_REPORTED_ERRORS:
                        job.errors.append({"file": item["original_name"], "error": str(exc)})
                    if unreachable >= UNREACHABLE_LIMIT:
                        job.status = "failed"
                        job.message = str(exc)
                        break
                except Exception as exc:
                    job.failed += 1
                    if len(job.errors) < MAX_REPORTED_ERRORS:
                        job.errors.append({"file": item["original_name"], "error": str(exc)})
                else:
                    unreachable = 0
                    job.faces += added
                    job.with_faces += bool(added)
            job.processed += 1
        if job.status != "failed":
            job.message = faces_message(job)

    def _run_convert(self, job: Job, items: list[dict[str, Any]]) -> None:
        job.status = "running"
        assert job.target
        for item in items:
            if job.cancel_requested:
                job.status = "cancelled"
                break
            try:
                result = self.library.convert(item, job.target)
            except Exception as exc:
                job.failed += 1
                if not isinstance(exc, EditError):
                    log.exception("converting %s failed", item["rel_path"])
                if len(job.errors) < MAX_REPORTED_ERRORS:
                    job.errors.append({"file": item["original_name"], "error": str(exc)})
            else:
                if result.status == "skipped":
                    job.skipped += 1
                else:
                    job.converted += 1
                    job.size_before += result.size_before
                    job.size_after += result.size_after
            job.processed += 1
        job.message = convert_message(job)


def _mb(size: int) -> str:
    for unit in ("B", "KB", "MB", "GB"):
        if size < 1024 or unit == "GB":
            return f"{size:.0f} {unit}" if unit == "B" else f"{size:.1f} {unit}"
        size /= 1024  # type: ignore[assignment]
    return ""  # pragma: no cover


def convert_message(job: Job) -> str:
    """What a conversion did, for the toast when it's done."""
    n = job.converted
    fmt = formats.find(job.target or "")
    word = "video" if fmt and fmt.kind == "video" else "photo"
    if n:
        out = (
            f"Converted {n} {word}{'s' * (n != 1)} to {job.target} "
            f"({_mb(job.size_before)} → {_mb(job.size_after)}). "
            f"The original{'s are' if n != 1 else ' is'} in the Trash"
        )
    else:
        out = "Nothing was converted"
    extra = [f"{job.skipped} already {job.target}"] if job.skipped else []
    if job.failed:
        extra.append(f"{job.failed} failed")
    return out + (f" ({', '.join(extra)})" if extra else "")


def faces_message(job: Job) -> str:
    """What a face-finding job found, for the toast when it's done."""
    if not job.faces:
        found = "No new faces found"
    else:
        found = (
            f"Found {job.faces} new face{'s' * (job.faces != 1)} in "
            f"{job.with_faces} photo{'s' * (job.with_faces != 1)}"
        )
    extra = [f"{job.skipped} looked at before"] if job.skipped else []
    if job.failed:
        extra.append(f"{job.failed} failed")
    return found + (f" ({', '.join(extra)})" if extra else "")
