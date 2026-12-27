"""Importing photos from zip files, and refusing hostile zips."""

from __future__ import annotations

import io
import stat
import struct
import time
import zipfile
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from conftest import LOCAL, make_image
from phobos import archives
from phobos.jobs import JobManager
from phobos.library import Library


def wait(job, timeout=15):
    deadline = time.monotonic() + timeout
    while job.finished_at is None:
        assert time.monotonic() < deadline, "job did not finish"
        time.sleep(0.02)
    return job


def jpeg(tmp: Path, name: str, color=(10, 20, 30), taken="2020:02:03 04:05:06") -> bytes:
    return make_image(tmp / name, color=color, taken=taken).read_bytes()


def write_zip(path: Path, entries: dict[str | zipfile.ZipInfo, bytes]) -> Path:
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return path


def import_zip(library: Library, path: Path):
    manager = JobManager(library, workers=2)
    try:
        return wait(manager.submit_import(path))
    finally:
        manager.shutdown()


def library_files(library: Library) -> list[Path]:
    return [p for p in library.settings.library_dir.rglob("*") if p.is_file()]


def test_folder_import_opens_zips(library: Library, tmp_path: Path, src_dir: Path):
    raw = tmp_path / "raw"
    a, b = jpeg(raw, "a.jpg"), jpeg(raw, "b.jpg", color=(200, 0, 0))
    write_zip(
        src_dir / "Backup.zip",
        {
            "Trip/IMG_1.jpg": a,
            "Trip/IMG_1 copy.jpg": a,  # duplicate inside the zip
            "b.jpg": b,
            "notes.txt": b"not a photo",
            "__MACOSX/Trip/._IMG_1.jpg": b"resource fork",
        },
    )
    make_image(src_dir / "loose.jpg", color=(0, 0, 200))

    job = import_zip(library, src_dir)
    assert (job.status, job.imported, job.duplicates, job.failed) == ("done", 3, 1, 0)
    assert job.total == 4  # the loose photo + 3 photos in the zip; other entries are ignored
    with library.conn() as conn:
        names = {r[0] for r in conn.execute("SELECT original_name FROM media")}
        sources = [r[0] for r in conn.execute("SELECT source FROM import_duplicates")]
    # Two workers race for the same content: either copy may win.
    assert names - {"IMG_1.jpg", "IMG_1 copy.jpg"} == {"b.jpg", "loose.jpg"} and len(names) == 3
    assert len(sources) == 1 and sources[0].startswith(f"{src_dir / 'Backup.zip'}/Trip/IMG_1")
    # Nothing is left behind in the scratch folder.
    assert not list(library.settings.incoming_dir.glob("zip-*"))


def test_zip_file_imported_directly_uses_entry_date(library: Library, tmp_path: Path):
    no_exif = make_image(tmp_path / "raw/plain.png", taken=None, model=None).read_bytes()
    info = zipfile.ZipInfo("plain.png", date_time=(2019, 7, 8, 9, 10, 12))
    path = write_zip(tmp_path / "one.zip", {info: no_exif})
    job = import_zip(library, path)
    assert job.imported == 1
    with library.conn() as conn:
        taken = conn.execute("SELECT taken_at FROM media").fetchone()[0]
    assert taken.startswith("2019-07-08T09:10:12")


def test_hostile_entry_names_never_escape(library: Library, tmp_path: Path):
    raw = tmp_path / "raw"
    path = write_zip(
        tmp_path / "evil.zip",
        {
            "../../escape.jpg": jpeg(raw, "1.jpg", color=(1, 1, 1)),
            "/etc/abs.jpg": jpeg(raw, "2.jpg", color=(2, 2, 2)),
            "..\\..\\win.jpg": jpeg(raw, "3.jpg", color=(3, 3, 3)),
        },
    )
    job = import_zip(library, path)
    assert (job.imported, job.failed) == (1, 2)  # ".." is refused, absolute names are tolerated
    # On Windows, zipfile already turns the \\ of the names into /.
    assert {e["file"].replace("\\", "/") for e in job.errors} == {
        "evil.zip/../../escape.jpg", "evil.zip/../../win.jpg"
    }  # fmt: skip
    assert all("suspicious" in e["error"] for e in job.errors)
    names = ("escape.jpg", "abs.jpg", "win.jpg")
    assert [p for p in tmp_path.parent.rglob("*") if p.name.endswith(names)] == []
    with library.conn() as conn:
        assert [r[0] for r in conn.execute("SELECT original_name FROM media")] == ["abs.jpg"]


def test_refused_entries(library: Library, tmp_path: Path):
    raw = tmp_path / "raw"
    link = zipfile.ZipInfo("link.jpg")
    link.create_system = 3
    link.external_attr = (stat.S_IFLNK | 0o777) << 16
    inner = io.BytesIO()
    write_zip(inner, {"x.jpg": jpeg(raw, "x.jpg", color=(9, 9, 9))})  # type: ignore[arg-type]
    path = write_zip(
        tmp_path / "mixed.zip",
        {
            link: b"/etc/passwd",
            "locked.jpg": b"secret",
            "nested.zip": inner.getvalue(),
            "ok.jpg": jpeg(raw, "ok.jpg"),
        },
    )
    data = bytearray(path.read_bytes())
    data[_central_entries(data)[1] + 8] |= 0x1  # "encrypted" flag on locked.jpg
    path.write_bytes(bytes(data))
    members, refused = archives.scan(path)
    assert [m.name for m in members] == ["ok.jpg"]
    reasons = {r.label: r.reason for r in refused}
    assert "links" in reasons["mixed.zip/link.jpg"]
    assert "password" in reasons["mixed.zip/locked.jpg"]
    assert "inside a zip" in reasons["mixed.zip/nested.zip"]

    job = import_zip(library, path)
    assert (job.imported, job.failed) == (1, 3)
    assert {e["file"] for e in job.errors} == set(reasons)


def test_bad_zip_is_reported(library: Library, tmp_path: Path):
    path = tmp_path / "broken.zip"
    path.write_bytes(b"PK\x03\x04 definitely not a zip")
    job = import_zip(library, path)
    assert job.status == "done" and job.failed == 1
    assert job.errors[0]["file"] == "broken.zip"
    assert "not a valid zip" in job.errors[0]["error"]


def test_compression_bomb_entry_refused(tmp_path: Path, monkeypatch):
    monkeypatch.setattr(archives, "RATIO_MIN_SIZE", 1024 * 1024)
    path = write_zip(tmp_path / "bomb.zip", {"bomb.bmp": bytes(8 * 1024 * 1024)})
    members, refused = archives.scan(path)
    assert members == [] and "zip bomb" in refused[0].reason


def test_limits_on_whole_zip(tmp_path: Path, monkeypatch):
    path = write_zip(tmp_path / "many.zip", {f"{i}.jpg": b"x" * 100 for i in range(5)})
    monkeypatch.setattr(archives, "MAX_MEMBERS", 4)
    with pytest.raises(archives.ArchiveError, match="entries"):
        archives.scan(path)
    monkeypatch.setattr(archives, "MAX_MEMBERS", 100)
    monkeypatch.setattr(archives, "MAX_TOTAL_SIZE", 400)
    with pytest.raises(archives.ArchiveError, match="unpacked"):
        archives.scan(path)
    monkeypatch.setattr(archives, "MAX_MEMBER_SIZE", 50)
    monkeypatch.setattr(archives, "MAX_TOTAL_SIZE", 10**9)
    members, refused = archives.scan(path)
    assert not members and all("too big" in r.reason for r in refused)


def _central_entries(data: bytes) -> list[int]:
    """Offsets of the central directory headers in a zip."""
    out, pos = [], data.find(b"PK\x01\x02")
    while pos != -1:
        out.append(pos)
        pos = data.find(b"PK\x01\x02", pos + 4)
    return out


def test_overlapping_entries_refused(tmp_path: Path):
    """Several names pointing at the same compressed bytes (the "better zip bomb")."""
    path = write_zip(tmp_path / "overlap.zip", {"a.jpg": b"a" * 1000, "b.jpg": b"b" * 1000})
    data = bytearray(path.read_bytes())
    first, second = _central_entries(data)
    data[second + 42 : second + 46] = data[first + 42 : first + 46]  # same local header offset
    path.write_bytes(bytes(data))
    with pytest.raises(archives.ArchiveError, match="overlapping"):
        archives.scan(path)


@pytest.mark.parametrize("delta", [-10, 10])
def test_entry_lying_about_its_size(library: Library, tmp_path: Path, delta: int):
    path = write_zip(tmp_path / "liar.zip", {"a.jpg": jpeg(tmp_path / "raw", "a.jpg")})
    data = bytearray(path.read_bytes())
    (central,) = _central_entries(data)
    size = struct.unpack_from("<I", data, central + 24)[0]
    struct.pack_into("<I", data, central + 24, size + delta)  # uncompressed size
    path.write_bytes(bytes(data))
    job = import_zip(library, path)
    assert (job.imported, job.failed) == (0, 1)
    assert library_files(library) == []
    assert not list(library.settings.incoming_dir.glob("zip-*"))


def test_not_enough_disk_space(library: Library, tmp_path: Path, monkeypatch):
    path = write_zip(tmp_path / "a.zip", {"a.jpg": jpeg(tmp_path / "raw", "a.jpg")})
    monkeypatch.setattr(archives, "DISK_RESERVE", 1 << 62)
    job = import_zip(library, path)
    assert job.failed == 1 and "free disk space" in job.errors[0]["error"]


def test_zip_cache_reopens_evicted_zips(tmp_path: Path):
    paths = [write_zip(tmp_path / f"{i}.zip", {"a.jpg": b"%d" % i}) for i in range(3)]
    cache = archives.ZipCache(size=1)
    try:
        for _ in range(2):
            for i, p in enumerate(paths):
                (member,), _ = archives.scan(p)
                with cache.open_member(member) as fh:
                    assert fh.read() == b"%d" % i
    finally:
        cache.close()


def test_rescan_ignores_zips_in_library(library: Library, tmp_path: Path):
    write_zip(library.settings.library_dir / "stray.zip", {"a.jpg": b"x"})
    new, _ = library.iter_unindexed()
    assert new == []


# --------------------------------------------------------------------------- browser


def test_browser_zip_upload(client: TestClient, tmp_path: Path, src_dir: Path):
    raw = tmp_path / "raw"
    a = jpeg(raw, "a.jpg")
    with (src_dir / "a.jpg").open("wb") as fh:
        fh.write(a)
    with (src_dir / "a.jpg").open("rb") as fh:
        first = client.post("/api/upload", files={"file": ("a.jpg", fh)}).json()
    data = io.BytesIO()
    write_zip(data, {"Trip/a.jpg": a, "Trip/b.jpg": jpeg(raw, "b.jpg", color=(7, 7, 7))})  # type: ignore[arg-type]

    r = client.post("/api/upload", files={"file": ("C:\\fake\\Holiday.zip", data.getvalue())})
    assert r.status_code == 200, r.text
    body = r.json()
    assert body["status"] == "unpacking" and body["name"] == "Holiday.zip"
    job_id = body["job"]["id"]
    deadline = time.monotonic() + 15
    while (job := client.get(f"/api/jobs/{job_id}").json())["finished_at"] is None:
        assert time.monotonic() < deadline
        time.sleep(0.05)
    assert (job["status"], job["kind"]) == ("done", "upload")
    assert (job["imported"], job["duplicates"]) == (1, 1)

    entry = next(h for h in client.get("/api/imports").json() if h["id"] == job["import_id"])
    assert entry["path"] == "Holiday.zip (from the browser)" and entry["windows_path"] is None
    dups = client.get(f"/api/imports/{entry['id']}/duplicates").json()["items"]
    assert [(d["source"], d["media"]["id"]) for d in dups] == [
        ("Holiday.zip/Trip/a.jpg", first["media_id"])
    ]
    # The uploaded zip is deleted once unpacked.
    assert list((client.app.state.library.settings.incoming_dir / "zips").iterdir()) == []


def test_leftover_scratch_cleared_on_start(no_ffmpeg):
    from phobos.web.app import create_app

    lib = Library(no_ffmpeg)
    (lib.zip_scratch() / "old.zip").write_bytes(b"x")
    (no_ffmpeg.incoming_dir / "zip-old.jpg").write_bytes(b"x")
    with TestClient(create_app(no_ffmpeg), base_url=LOCAL, headers={"X-Phobos": "1"}):
        pass
    assert not list(no_ffmpeg.incoming_dir.glob("zip*/*")) and not list(
        no_ffmpeg.incoming_dir.glob("zip-*")
    )
