"""File formats: shown on every item, a filter, and converting photos and videos."""

from __future__ import annotations

import json
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import ExifTags, Image

from conftest import LOCAL, make_image, make_mp4
from phobos import formats
from phobos.config import Settings

FFMPEG = shutil.which("ffmpeg")
needs_ffmpeg = pytest.mark.skipif(
    not (FFMPEG and shutil.which("ffprobe")), reason="ffmpeg isn't installed"
)


def upload(client: TestClient, path: Path) -> int:
    with path.open("rb") as fh:
        r = client.post("/api/upload", files={"file": (path.name, fh)})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "imported", r.json()
    return r.json()["media_id"]


def ids_of(client: TestClient, **params) -> list[int]:
    r = client.get("/api/media", params=params)
    assert r.status_code == 200, r.text
    return sorted(i["id"] for i in r.json()["items"])


def wait(client: TestClient, job: dict[str, Any]) -> dict[str, Any]:
    for _ in range(600):
        job = client.get(f"/api/jobs/{job['id']}").json()
        if job["finished_at"]:
            return job
        time.sleep(0.05)
    raise AssertionError(f"job didn't finish: {job}")


def convert(client: TestClient, ids: list[int], to: str) -> dict[str, Any]:
    r = client.post("/api/jobs/convert", json={"ids": ids, "to": to})
    assert r.status_code == 202, r.text
    return wait(client, r.json())


@pytest.fixture
def mixed(client: TestClient, src_dir: Path) -> dict[str, int]:
    return {
        "jpg": upload(client, make_image(src_dir / "a.jpg")),
        "jpeg": upload(client, make_image(src_dir / "b.JPEG", color="blue")),
        "png": upload(client, make_image(src_dir / "c.png", color="green")),
        "heic": upload(client, make_image(src_dir / "d.heic", color="yellow")),
        "mp4": upload(client, make_mp4(src_dir / "e.mp4")),
        "mov": upload(client, make_mp4(src_dir / "f.mov", duration=3)),
    }


# ------------------------------------------------------------------ seeing formats


def test_every_item_says_its_format(client: TestClient, mixed):
    names = {k: client.get(f"/api/media/{mid}").json()["format"] for k, mid in mixed.items()}
    assert names == {"jpg": "JPEG", "jpeg": "JPEG", "png": "PNG", "heic": "HEIC",
                     "mp4": "MP4", "mov": "MOV"}  # fmt: skip
    listed = {i["id"]: i["format"] for i in client.get("/api/media").json()["items"]}
    assert listed[mixed["heic"]] == "HEIC"


def test_format_filter_and_summary(client: TestClient, mixed):
    assert ids_of(client, format="jpeg") == sorted([mixed["jpg"], mixed["jpeg"]])
    assert ids_of(client, format="HEIC") == [mixed["heic"]]
    assert ids_of(client, format="mov", kind="video") == [mixed["mov"]]
    assert ids_of(client, format="WebP") == []
    assert client.get("/api/media", params={"format": "doc"}).status_code == 422
    assert client.get("/api/timeline", params={"format": "png"}).json()[0]["count"] == 1

    assert client.get("/api/formats").json() == [
        {"name": "JPEG", "kind": "image", "count": 2},
        {"name": "HEIC", "kind": "image", "count": 1},
        {"name": "PNG", "kind": "image", "count": 1},
        {"name": "MOV", "kind": "video", "count": 1},
        {"name": "MP4", "kind": "video", "count": 1},
    ]
    # The trash isn't counted.
    client.post("/api/media/actions", json={"ids": [mixed["png"]], "action": "trash"})
    assert "PNG" not in [f["name"] for f in client.get("/api/formats").json()]


def test_conversions_on_offer(client: TestClient):
    conv = client.get("/api/info").json()["conversions"]
    assert {"JPEG", "PNG", "WebP"} <= set(conv["image"])
    assert conv["video"] == []  # this client runs without ffmpeg
    assert formats.find("heif") is None and formats.find("heic").exts == (".heic", ".heif")


# ------------------------------------------------------------------ converting photos


def test_converting_a_photo_keeps_everything_and_trashes_the_original(
    client: TestClient, src_dir: Path, settings: Settings
):
    src = make_image(src_dir / "IMG_1.heic", gps=(-34.6037, -58.3816), orientation=6)
    mid = upload(client, src)
    rosa = client.post("/api/people", json={"name": "Rosa"}).json()["id"]
    face = {"x": 0.1, "y": 0.2, "w": 0.3, "h": 0.4}
    client.put(f"/api/media/{mid}/people/{rosa}", json={"face": face})
    album = client.post("/api/albums", json={"name": "Trip"}).json()["id"]
    client.post(
        "/api/media/actions", json={"ids": [mid], "action": "add_to_album", "album_id": album}
    )
    client.patch(
        f"/api/media/{mid}", json={"favorite": True, "tags": ["beach"], "description": "hi"}
    )
    client.patch(f"/api/people/{rosa}", json={"cover_media_id": mid})
    before = client.get(f"/api/media/{mid}").json()

    job = convert(client, [mid], "jpeg")
    assert (job["kind"], job["status"], job["target"], job["converted"]) == (
        "convert",
        "done",
        "JPEG",
        1,
    )
    assert job["message"].startswith("Converted 1 photo to JPEG (")
    assert job["message"].endswith("The original is in the Trash")

    assert client.get(f"/api/media/{mid}").json()["deleted_at"]
    [new] = client.get("/api/media").json()["items"]
    copy = client.get(f"/api/media/{new['id']}").json()
    assert (copy["format"], copy["mime"], copy["original_name"]) == (
        "JPEG",
        "image/jpeg",
        "IMG_1.jpg",
    )
    assert copy["rel_path"].endswith(".jpg")
    for key in ("taken_at", "favorite", "description", "tags", "city", "country", "albums"):
        assert copy[key] == before[key], key
    assert (copy["width"], copy["height"]) == (48, 64)  # upright now
    [(name, moved)] = [(p["name"], p["face"]) for p in copy["people"]]
    assert (name, moved) == ("Rosa", pytest.approx(face))
    assert client.get(f"/api/people/{rosa}").json()["cover_id"] == copy["id"]

    # The file itself keeps the camera date and GPS, without the turn.
    with Image.open(settings.library_dir / copy["rel_path"]) as im:
        exif = im.getexif()
        assert im.format == "JPEG"
        assert exif.get(0x0112) is None
        assert exif.get_ifd(ExifTags.IFD.Exif)[0x9003] == "2023:05:06 07:08:09"
        assert exif.get_ifd(ExifTags.IFD.GPSInfo)[1] == "S"


def test_photo_conversions(client: TestClient, src_dir: Path, settings: Settings):
    # Transparency becomes white in a JPEG.
    see_through = src_dir / "logo.png"
    img = Image.new("RGBA", (20, 10), (0, 0, 0, 0))
    img.paste((255, 0, 0, 255), (0, 0, 10, 10))
    img.save(see_through)
    logo = upload(client, see_through)
    already = upload(client, make_image(src_dir / "a.jpg"))
    job = convert(client, [logo, already], "JPEG")
    assert (job["converted"], job["skipped"], job["failed"]) == (1, 1, 0)
    assert "(1 already JPEG)" in job["message"]
    assert client.get(f"/api/media/{already}").json()["deleted_at"] is None
    copy = next(
        i for i in client.get("/api/media").json()["items"] if i["id"] not in (logo, already)
    )
    with Image.open(settings.library_dir / copy["rel_path"]) as im:
        assert im.getpixel((15, 5))[0] > 240 and im.getpixel((15, 5))[1] > 240  # white
        assert im.getpixel((5, 5))[1] < 40  # still red

    for i, target in enumerate(client.get("/api/info").json()["conversions"]["image"]):
        mid = upload(client, make_image(src_dir / f"for-{target}.bmp", color=(9, 99, i * 40)))
        job = convert(client, [mid], target)
        assert (job["status"], job["converted"]) == ("done", 1), (target, job)


def test_animated_photos_only_convert_to_animated_formats(
    client: TestClient, src_dir: Path, settings: Settings
):
    gif = src_dir / "wave.gif"
    frames = [Image.new("RGB", (16, 16), c) for c in ("red", "green", "blue")]
    frames[0].save(gif, save_all=True, append_images=frames[1:], duration=100, loop=0)
    mid = upload(client, gif)
    job = convert(client, [mid], "JPEG")
    assert (job["converted"], job["failed"]) == (0, 1)
    assert "animated" in job["errors"][0]["error"]
    assert job["message"] == "Nothing was converted (1 failed)"
    assert client.get(f"/api/media/{mid}").json()["deleted_at"] is None

    assert convert(client, [mid], "WebP")["converted"] == 1
    copy = client.get("/api/media", params={"format": "webp"}).json()["items"][0]
    with Image.open(settings.library_dir / copy["rel_path"]) as im:
        assert im.n_frames == 3


def test_converting_counts_as_heuristics_savings(client: TestClient, src_dir: Path):
    mid = upload(client, make_image(src_dir / "a.png"))
    before = client.get(f"/api/media/{mid}").json()["size"]
    convert(client, [mid], "JPEG")
    [copy] = ids_of(client)
    after = client.get(f"/api/media/{copy}").json()["size"]
    savings = client.get("/api/metrics").json()["savings"]
    assert savings["pending"] == {"items": 1, "bytes": before - after}

    client.delete("/api/trash")
    savings = client.get("/api/metrics").json()["savings"]
    assert savings["freed"] == {"items": 1, "bytes": before - after}
    assert [(c["id"], c["label"]) for c in savings["by_category"]] == [
        ("convert", "Converted to another format")
    ]
    assert (savings["deleted"]["items"], savings["deleted"]["bytes"]) == (1, before)


def test_converting_again_brings_back_the_earlier_copy(client: TestClient, src_dir: Path):
    mid = upload(client, make_image(src_dir / "a.png"))
    convert(client, [mid], "JPEG")
    [copy] = ids_of(client)
    # Undo by hand: the copy goes to the trash and the original comes back.
    client.post("/api/media/actions", json={"ids": [copy], "action": "trash"})
    client.post("/api/media/actions", json={"ids": [mid], "action": "restore"})
    job = convert(client, [mid], "JPEG")
    assert job["converted"] == 1
    assert ids_of(client) == [copy]


def test_convert_job_validation(client: TestClient, mixed):
    def start(ids, to):
        return client.post("/api/jobs/convert", json={"ids": ids, "to": to})

    assert start([mixed["png"]], "GIF").status_code == 422  # can't write GIFs
    assert start([mixed["png"]], "docx").status_code == 422
    assert start([mixed["mp4"]], "MP4").status_code == 422  # no ffmpeg here
    r = start([mixed["mp4"], 999], "WebP")
    assert (r.status_code, r.json()["detail"]) == (422, "There are no photos to convert to WebP.")
    client.post("/api/media/actions", json={"ids": [mixed["png"]], "action": "trash"})
    assert start([mixed["png"]], "WebP").status_code == 422
    # Videos picked along with photos are left out of a photo conversion.
    job = wait(client, start([mixed["jpg"], mixed["mp4"]], "WebP").json())
    assert (job["total"], job["converted"], job["path"]) == (1, 1, "1 photo to WebP")
    assert client.get("/api/imports").json() == [
        r for r in client.get("/api/imports").json() if r["kind"] == "upload"
    ]


# ------------------------------------------------------------------ converting videos


@pytest.fixture
def video_client(settings: Settings):
    from phobos.web.app import create_app

    assert settings.ffmpeg
    with TestClient(create_app(settings), base_url=LOCAL, headers={"X-Phobos": "1"}) as c:
        yield c


def make_video(path: Path, codec: str) -> Path:
    """A real one-second video with sound (ffmpeg's test pattern and a beep)."""
    subprocess.run(
        [FFMPEG, "-v", "error", "-y", "-f", "lavfi", "-i", "testsrc=size=96x64:rate=10:duration=1",
         "-f", "lavfi", "-i", "sine=duration=1", "-c:v", codec, "-shortest",
         "-metadata", "creation_time=2021-03-04T05:06:07Z", str(path)],
        check=True, capture_output=True,
    )  # fmt: skip
    return path


def codecs(path: Path) -> list[str]:
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-of", "json", "-show_streams", str(path)],
        check=True, capture_output=True,
    ).stdout  # fmt: skip
    return [s["codec_name"] for s in json.loads(out)["streams"]]


@needs_ffmpeg
def test_converting_videos(video_client: TestClient, src_dir: Path, settings: Settings):
    client = video_client
    assert client.get("/api/info").json()["conversions"]["video"] == ["MP4", "WebM"]
    mov = upload(client, make_video(src_dir / "clip.mov", "libx264"))
    avi = upload(client, make_video(src_dir / "old.avi", "mpeg4"))
    taken = client.get(f"/api/media/{mov}").json()["taken_at"]

    # H.264 in a MOV only needs a new box: repackaged, not re-encoded.
    job = convert(client, [mov, avi], "MP4")
    assert (job["status"], job["converted"], job["failed"]) == ("done", 2, 0), job
    assert job["message"].endswith("The originals are in the Trash")
    copies = client.get("/api/media", params={"format": "MP4"}).json()["items"]
    by_name = {c["original_name"]: c for c in copies}
    assert set(by_name) == {"clip.mp4", "old.mp4"}
    assert by_name["clip.mp4"]["taken_at"] == taken
    assert by_name["clip.mp4"]["duration"] == pytest.approx(1, abs=0.2)
    assert codecs(settings.library_dir / by_name["clip.mp4"]["rel_path"])[0] == "h264"
    assert codecs(settings.library_dir / by_name["old.mp4"]["rel_path"]) == ["h264", "aac"]
    assert ids_of(client, trash=True) == sorted([mov, avi])

    job = convert(client, [by_name["old.mp4"]["id"]], "webm")
    assert job["converted"] == 1, job
    [webm] = client.get("/api/media", params={"format": "WebM"}).json()["items"]
    assert codecs(settings.library_dir / webm["rel_path"]) == ["vp9", "opus"]
