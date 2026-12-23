"""Importing straight into an album, in every way there is to import."""

from __future__ import annotations

import io
import time
import zipfile
from pathlib import Path

import pytest
import yaml
from fastapi.testclient import TestClient

from conftest import make_image
from phobos import repo
from phobos.__main__ import main
from phobos.jobs import JobManager
from phobos.library import ImportResult, Library


def wait(client: TestClient, job_id: str) -> dict:
    deadline = time.monotonic() + 15
    while (job := client.get(f"/api/jobs/{job_id}").json())["finished_at"] is None:
        assert time.monotonic() < deadline
        time.sleep(0.02)
    return job


def names(client: TestClient, album_id: int) -> list[str]:
    items = client.get("/api/media", params={"album": album_id}).json()["items"]
    return sorted(i["original_name"] for i in items)


def albums(client: TestClient) -> list[dict]:
    return client.get("/api/albums").json()


def upload(client: TestClient, path: Path, **data) -> dict:
    with path.open("rb") as fh:
        r = client.post("/api/upload", files={"file": (path.name, fh)}, data=data)
    assert r.status_code == 200, r.text
    return r.json()


@pytest.fixture
def album(client: TestClient) -> int:
    return client.post("/api/albums", json={"name": "Trip"}).json()["id"]


def test_folder_into_existing_album(client: TestClient, src_dir: Path, album: int):
    make_image(src_dir / "a.jpg")
    make_image(src_dir / "sub/b.jpg", color="blue")
    raw = make_image(src_dir / "raw.jpg", color="green")
    with zipfile.ZipFile(src_dir / "more.zip", "w") as z:
        z.write(raw, "c.jpg")
    raw.unlink()
    upload(client, src_dir / "a.jpg")  # already in the library: goes in the album too
    r = client.post("/api/imports", json={"path": str(src_dir), "album_id": album})
    assert r.status_code == 202 and r.json()["album_name"] == "Trip"
    job = wait(client, r.json()["id"])
    assert (job["status"], job["imported"], job["duplicates"]) == ("done", 2, 1)
    assert names(client, album) == ["a.jpg", "b.jpg", "c.jpg"]


def test_folder_into_new_album(client: TestClient, src_dir: Path):
    make_image(src_dir / "a.jpg")
    body = {"path": str(src_dir), "new_album": "  Été "}
    job = client.post("/api/imports", json=body).json()
    assert [a["name"] for a in albums(client)] == ["Été"]  # there as soon as it starts
    assert wait(client, job["id"])["status"] == "done"
    assert names(client, job["album_id"]) == ["a.jpg"]
    # The same name again, in another case, is the same album.
    again = client.post("/api/imports", json={**body, "new_album": "ÉTÉ"}).json()
    wait(client, again["id"])
    assert again["album_id"] == job["album_id"] and len(albums(client)) == 1


def test_no_album_left_behind_by_a_refused_import(client: TestClient, src_dir: Path, no_ffmpeg):
    def post(**body) -> int:
        return client.post("/api/imports", json={"path": str(src_dir), **body}).status_code

    assert post(path=str(src_dir / "nope"), new_album="X") == 404
    assert post(path=str(no_ffmpeg.library_dir), new_album="X") == 400
    assert post(new_album="  ") == 422
    assert post(new_album="X", album_id=1) == 422
    assert post(album_id=999) == 404
    assert albums(client) == [] and client.get("/api/jobs").json() == []


def test_browser_uploads_into_album(client: TestClient, src_dir: Path, album: int):
    a = make_image(src_dir / "a.jpg")
    b = make_image(src_dir / "b.jpg", color="blue")
    upload(client, a)
    assert names(client, album) == []
    assert upload(client, a, album_id=album)["status"] == "duplicate"
    assert upload(client, b, album_id=album)["status"] == "imported"
    data = io.BytesIO()
    with zipfile.ZipFile(data, "w") as z:
        z.write(make_image(src_dir / "c.jpg", color="green"), "c.jpg")
    files = {"file": ("x.zip", data.getvalue())}
    r = client.post("/api/upload", files=files, data={"album_id": album})
    assert wait(client, r.json()["job"]["id"])["status"] == "done"
    assert names(client, album) == ["a.jpg", "b.jpg", "c.jpg"]

    missing = client.post("/api/upload", files=files, data={"album_id": 999})
    assert missing.status_code == 404


def test_trashed_duplicate_stays_out(client: TestClient, src_dir: Path, album: int):
    a = make_image(src_dir / "a.jpg")
    mid = upload(client, a)["media_id"]
    client.post("/api/media/actions", json={"ids": [mid], "action": "trash"})
    assert upload(client, a, album_id=album)["status"] == "duplicate"
    client.post("/api/media/actions", json={"ids": [mid], "action": "restore"})
    assert names(client, album) == []


def test_album_deleted_while_importing(library: Library, src_dir: Path, monkeypatch):
    for i in range(4):
        make_image(src_dir / f"{i}.jpg", color=(i * 50, 0, 0))
    with library.conn() as conn:
        album = repo.create_album(conn, "Gone")
    real = library.import_file

    def import_file(*args, **kwargs) -> ImportResult:
        with library.conn() as conn:
            repo.delete_album(conn, album)
        return real(*args, **kwargs)

    monkeypatch.setattr(library, "import_file", import_file)
    jobs = JobManager(library, workers=2)
    job = jobs.submit_import(src_dir, album_id=album)
    jobs._runner.shutdown(wait=True)
    assert (job.status, job.imported, job.failed) == ("done", 4, 0)
    assert "“Gone” was deleted" in job.message


def test_cancelled_import_keeps_album_in_step(library: Library, src_dir: Path, monkeypatch):
    """Files that were being imported when cancelling still end up in the album."""
    for i in range(12):
        make_image(src_dir / f"{i}.jpg", color=(i * 20, 0, 0))
    jobs = JobManager(library, workers=3)
    real = library.import_file

    def import_file(*args, **kwargs) -> ImportResult:
        for job in jobs.active():
            jobs.cancel(job.id)
        time.sleep(0.05)
        return real(*args, **kwargs)

    monkeypatch.setattr(library, "import_file", import_file)
    job = jobs.submit_import(src_dir, new_album="Half")
    jobs._runner.shutdown(wait=True)
    with library.conn() as conn:
        in_library = conn.execute("SELECT COUNT(*) FROM media").fetchone()[0]
        in_album = conn.execute("SELECT COUNT(*) FROM album_media").fetchone()[0]
    assert job.status in ("cancelled", "done")
    assert in_library == in_album == job.imported


def test_cli_import_into_album(tmp_path: Path, src_dir: Path, capsys):
    cfg = tmp_path / "config.yaml"
    cfg.write_text(
        yaml.safe_dump({"library_dir": str(tmp_path / "lib"), "data_dir": str(tmp_path / "data")})
    )
    make_image(src_dir / "a.jpg")
    assert main(["--config", str(cfg), "import", str(src_dir), "--album", "Trip"]) == 0
    assert "album: Trip" in capsys.readouterr().out
    assert main(["--config", str(cfg), "info"]) == 0
    assert "albums:      1" in capsys.readouterr().out
    with pytest.raises(SystemExit):
        main(["--config", str(cfg), "import", str(src_dir), "--album", " "])
