"""Face detection: asking a detection server, tagging what it finds as "Unknown", and
naming those faces."""

from __future__ import annotations

import io
import json
import threading
import time
from collections.abc import Callable, Iterator
from email.parser import BytesParser
from email.policy import HTTP
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient
from PIL import Image

from conftest import LOCAL, make_image
from phobos import detect
from phobos.config import Settings

# Pixel boxes ([left, top, right, bottom]) in the 64 x 48 test photos.
LEFT_FACE = [8, 12, 24, 30]
RIGHT_FACE = [40, 10, 56, 28]


class FakeDetector:
    """A detection server on localhost that answers with ``reply(image, kind)``."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.reply: Callable[[Image.Image, str], Any] = lambda img, kind: {
            "detections": [
                {"box": LEFT_FACE, "score": 0.99},
                {"box": RIGHT_FACE, "score": 0.8, "label": "face"},
            ]
        }
        self.status = 200
        fake = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:
                body = self.rfile.read(int(self.headers["Content-Length"]))
                if self.headers["Content-Type"] == "application/json":  # by path
                    asked = json.loads(body)
                    img = Image.open(asked["path"])
                    assert img.size == (asked["width"], asked["height"])
                    fake.requests.append({**asked, "format": img.format})
                    return self.answer(fake.reply(img, asked["kind"]))
                head = f"Content-Type: {self.headers['Content-Type']}\r\n\r\n".encode()
                msg = BytesParser(policy=HTTP).parsebytes(head + body)
                fields = {p.get_param("name", header="content-disposition"): p
                          for p in msg.iter_parts()}  # fmt: skip
                kind = fields["kind"].get_content().strip()
                image_part = fields["image"]
                img = Image.open(io.BytesIO(image_part.get_payload(decode=True)))
                kept = {"kind": kind, "type": image_part.get_content_type()}
                fake.requests.append({**kept, "size": img.size, "format": img.format})
                self.answer(fake.reply(img, kind))

            def answer(self, data: Any) -> None:
                out = json.dumps(data).encode()
                self.send_response(fake.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(out)))
                self.end_headers()
                self.wfile.write(out)

            def log_message(self, *args: Any) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.url = f"http://127.0.0.1:{self.server.server_port}/detect"
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def detector() -> Iterator[FakeDetector]:
    fake = FakeDetector()
    yield fake
    fake.close()


@pytest.fixture
def client(no_ffmpeg: Settings, detector: FakeDetector):
    from phobos.web.app import create_app

    no_ffmpeg.detectors = {"faces": detector.url}
    with TestClient(create_app(no_ffmpeg), base_url=LOCAL, headers={"X-Phobos": "1"}) as c:
        yield c


def upload(client: TestClient, path: Path) -> int:
    with path.open("rb") as fh:
        r = client.post("/api/upload", files={"file": (path.name, fh)})
    assert r.status_code == 200, r.text
    return r.json()["media_id"]


@pytest.fixture
def photos(client: TestClient, src_dir: Path) -> list[int]:
    return [
        upload(client, make_image(src_dir / f"{i}.jpg", color=(i * 60, 20, 20))) for i in range(3)
    ]


def wait(client: TestClient, job: dict[str, Any]) -> dict[str, Any]:
    for _ in range(200):
        job = client.get(f"/api/jobs/{job['id']}").json()
        if job["finished_at"]:
            return job
        time.sleep(0.05)
    raise AssertionError(f"job didn't finish: {job}")


def find_faces(client: TestClient, **body: Any) -> dict[str, Any]:
    r = client.post("/api/jobs/faces", json=body)
    assert r.status_code == 202, r.text
    return wait(client, r.json())


def unknown(client: TestClient) -> dict[str, Any]:
    person = next(p for p in client.get("/api/people").json() if p["is_unknown"])
    assert person["id"] == client.get("/api/info").json()["unknown_person_id"]
    return person


def approx(box: dict[str, float]) -> dict[str, float]:
    return {k: pytest.approx(v, abs=1e-6) for k, v in box.items()}


def frac(box: list[int], size: tuple[int, int] = (64, 48)) -> dict[str, float]:
    (left, top, right, bottom), (w, h) = box, size
    return {"x": left / w, "y": top / h, "w": (right - left) / w, "h": (bottom - top) / h}


# ------------------------------------------------------------------ asking the server


def test_detect_sends_the_upright_photo_and_returns_fractions(
    client: TestClient, detector: FakeDetector, src_dir: Path
):
    # Orientation 6: stored 64 x 48, shown (and sent) 48 x 64.
    mid = upload(client, make_image(src_dir / "turned.jpg", orientation=6))
    box = {"x": 12, "y": 16, "w": 24, "h": 32}
    detector.reply = lambda img, kind: {"detections": [{"box": box}]}
    r = client.post(f"/api/media/{mid}/detect", params={"kind": "faces"})
    assert r.status_code == 200, r.text
    assert detector.requests == [
        {"kind": "faces", "type": "image/jpeg", "size": (48, 64), "format": "JPEG"}
    ]
    out = r.json()
    assert (out["media_id"], out["kind"]) == (mid, "faces")
    [face] = out["items"]
    assert (face["label"], face["score"]) == ("face", None)
    assert face["box"] == approx({"x": 0.25, "y": 0.25, "w": 0.5, "h": 0.5})
    # Asking tags nobody.
    assert client.get(f"/api/media/{mid}").json()["people"] == []


def test_parse_reads_lists_boxes_and_drops_noise():
    size = (100, 50)
    found = detect.parse(
        [
            {"box": [10, 5, 30, 25], "score": 0.5},
            {"box": {"x": -10, "y": 40, "w": 30, "h": 20}, "score": 2},  # clipped to the picture
            {"box": [50, 20, 50.5, 30]},  # thinner than 1%: noise
        ],
        size,
        "faces",
    )
    assert [(d.label, d.score) for d in found] == [("face", 1.0), ("face", 0.5)]
    assert found[0].box == approx({"x": 0, "y": 0.8, "w": 0.2, "h": 0.2})
    assert found[1].box == approx({"x": 0.1, "y": 0.1, "w": 0.2, "h": 0.4})
    with pytest.raises(detect.DetectionError, match="no list"):
        detect.parse({"faces": 3}, size, "faces")
    with pytest.raises(detect.DetectionError, match="can't read"):
        detect.parse([{"box": [1, 2, 3]}], size, "faces")


def test_detect_errors(client: TestClient, detector: FakeDetector, photos, src_dir: Path):
    mid = photos[0]
    detector.status = 500
    r = client.post(f"/api/media/{mid}/detect")
    assert r.status_code == 502
    assert "500" in r.json()["detail"]
    detector.status = 200
    detector.reply = lambda img, kind: "nope"
    assert client.post(f"/api/media/{mid}/detect").status_code == 502
    detector.close()
    r = client.post(f"/api/media/{mid}/detect")
    assert r.status_code == 503
    assert "Couldn't reach" in r.json()["detail"]
    assert client.post(f"/api/media/{mid}/detect", params={"kind": "cats"}).status_code == 422
    assert client.post("/api/media/999/detect").status_code == 404


def test_without_a_detector(no_ffmpeg: Settings, src_dir: Path):
    from phobos.web.app import create_app

    with TestClient(create_app(no_ffmpeg), base_url=LOCAL, headers={"X-Phobos": "1"}) as c:
        assert c.get("/api/info").json()["detectors"] == []
        mid = upload(c, make_image(src_dir / "a.jpg"))
        assert c.post(f"/api/media/{mid}/detect").status_code == 409
        assert c.post("/api/jobs/faces", json={"ids": [mid]}).status_code == 409


def test_detector_settings():
    s = Settings(detectors={"faces": " http://localhost:8010/detect "})
    assert s.detectors == {"faces": "http://localhost:8010/detect"}
    assert not any("detector" in w for w in s.warnings())
    remote = Settings(detectors={"faces": "https://faces.example.com/detect"})
    assert any("leave your machine" in w for w in remote.warnings())
    with pytest.raises(ValueError, match="unknown detectors"):
        Settings(detectors={"cars": "http://localhost:1"})


# ------------------------------------------------------------------ finding faces


def test_finding_faces_tags_them_unknown(client: TestClient, detector: FakeDetector, photos):
    assert client.get("/api/info").json()["detectors"] == ["faces"]
    rosa = client.post("/api/people", json={"name": "Rosa"}).json()["id"]
    # Rosa is already marked (by hand) where the detector finds the left face.
    near_left = {"x": 0.13, "y": 0.26, "w": 0.25, "h": 0.36}
    client.put(f"/api/media/{photos[0]}/people/{rosa}", json={"face": near_left})

    job = find_faces(client, ids=photos[:2])
    assert (job["kind"], job["status"], job["total"], job["processed"]) == ("faces", "done", 2, 2)
    assert (job["faces"], job["with_faces"]) == (3, 2)
    assert job["message"] == "Found 3 new faces in 2 photos"
    who = unknown(client)
    assert job["unknown_person_id"] == who["id"]
    assert (who["name"], who["count"], who["faces"]) == ("Unknown", 2, 3)

    first = client.get(f"/api/media/{photos[0]}").json()["people"]
    assert [(p["name"], p["unknown"]) for p in first] == [("Rosa", False), ("Unknown", True)]
    assert first[0]["face"] == near_left  # left alone
    assert first[1]["face"] == approx(frac(RIGHT_FACE))
    assert first[1]["score"] == pytest.approx(0.8)
    second = client.get(f"/api/media/{photos[1]}").json()["people"]
    assert [p["face"] for p in second] == [approx(frac(LEFT_FACE)), approx(frac(RIGHT_FACE))]
    assert len({p["face_id"] for p in second}) == 2
    r = client.get("/api/media", params={"person": who["id"]})
    assert sorted(i["id"] for i in r.json()["items"]) == sorted(photos[:2])

    # Photos looked at before are skipped; looking again doesn't add the same faces twice.
    sent = len(detector.requests)
    job = find_faces(client, ids=photos)
    assert (job["skipped"], job["faces"], len(detector.requests)) == (2, 2, sent + 1)
    assert job["message"] == "Found 2 new faces in 1 photo (2 looked at before)"
    job = find_faces(client, ids=photos, again=True)
    assert (job["skipped"], job["faces"]) == (0, 0)
    assert job["message"] == "No new faces found"
    assert unknown(client)["faces"] == 5


def test_finding_faces_in_an_album(client: TestClient, photos, src_dir: Path):
    album = client.post("/api/albums", json={"name": "Trip"}).json()["id"]
    from conftest import make_mp4

    video = upload(client, make_mp4(src_dir / "clip.mp4"))
    client.post(
        "/api/media/actions",
        json={"ids": [photos[1], photos[2], video], "action": "add_to_album", "album_id": album},
    )
    job = find_faces(client, album_id=album)
    assert (job["path"], job["total"], job["faces"]) == ("Album “Trip”", 2, 4)  # no video
    assert client.get(f"/api/media/{photos[0]}").json()["people"] == []

    empty = client.post("/api/albums", json={"name": "Empty"}).json()["id"]
    assert client.post("/api/jobs/faces", json={"album_id": empty}).status_code == 422
    assert client.post("/api/jobs/faces", json={"ids": [video]}).status_code == 422
    assert client.post("/api/jobs/faces", json={"album_id": 999}).status_code == 404
    assert client.post("/api/jobs/faces", json={}).status_code == 422
    body = {"ids": [photos[0]], "album_id": album}
    assert client.post("/api/jobs/faces", json=body).status_code == 422


def test_face_job_gives_up_when_the_detector_is_gone(
    client: TestClient, detector: FakeDetector, src_dir: Path
):
    ids = [upload(client, make_image(src_dir / f"{i}.jpg", color=(i * 40, 9, 9))) for i in range(5)]
    detector.close()
    job = find_faces(client, ids=ids)
    assert (job["status"], job["processed"], job["failed"]) == ("failed", 2, 3)
    assert "Couldn't reach" in job["message"]
    # Nothing was marked as looked at: running it again tries them all.
    assert unknown(client)["faces"] == 0


def test_face_jobs_stay_off_the_import_history(client: TestClient, photos):
    find_faces(client, ids=photos)
    assert all(r["kind"] == "upload" for r in client.get("/api/imports").json())


# ------------------------------------------------------------------ naming unknown faces


def test_naming_unknown_faces(client: TestClient, photos):
    find_faces(client, ids=photos[:2])
    page = client.get("/api/faces/unknown").json()
    assert page["total"] == 4
    newest_first = [f["media"]["id"] for f in page["items"]]
    assert newest_first == sorted(newest_first, key=lambda i: -photos.index(i))
    face = page["items"][0]
    assert face["face"] == approx(frac(LEFT_FACE))
    assert face["media"]["thumb_url"].startswith(f"/api/media/{face['media']['id']}/thumb")

    r = client.get(face["thumb_url"])
    assert (r.status_code, r.headers["content-type"]) == (200, "image/webp")
    assert max(Image.open(io.BytesIO(r.content)).size) <= 192

    rosa = client.post("/api/people", json={"name": "Rosa"}).json()["id"]
    r = client.patch(f"/api/faces/{face['id']}", json={"person_id": rosa})
    assert r.status_code == 200, r.text
    names = [(p["name"], p["face_id"]) for p in r.json()["people"]]
    assert names[0] == ("Rosa", face["id"])
    assert [n for n, _ in names] == ["Rosa", "Unknown"]
    assert client.get(f"/api/people/{rosa}").json()["cover_id"] == face["media"]["id"]

    # Rosa is in that photo already: the other face there can't be her too.
    other = next(f for f in page["items"][1:] if f["media"]["id"] == face["media"]["id"])
    r = client.patch(f"/api/faces/{other['id']}", json={"person_id": rosa})
    assert r.status_code == 409
    assert "already tagged" in r.json()["detail"]

    # Not a face worth naming: untag it.
    r = client.delete(f"/api/faces/{other['id']}")
    assert [p["name"] for p in r.json()["people"]] == ["Rosa"]
    assert client.get("/api/faces/unknown").json()["total"] == 2
    assert unknown(client)["count"] == 1

    # A box can move, and an "Unknown" face can be given back to Unknown.
    moved = {"x": 0.5, "y": 0.5, "w": 0.25, "h": 0.25}
    r = client.patch(f"/api/faces/{face['id']}", json={"face": moved})
    assert r.json()["people"][0]["face"] == moved
    who = unknown(client)["id"]
    client.patch(f"/api/faces/{face['id']}", json={"person_id": who})
    assert client.get("/api/faces/unknown").json()["total"] == 3

    assert client.patch("/api/faces/999", json={"person_id": rosa}).status_code == 404
    assert client.patch(f"/api/faces/{face['id']}", json={"person_id": 999}).status_code == 404
    assert client.delete("/api/faces/999").status_code == 404
    # Trashed photos' faces aren't listed.
    client.post("/api/media/actions", json={"ids": photos[:2], "action": "trash"})
    assert client.get("/api/faces/unknown").json() == {"total": 0, "offset": 0, "items": []}


def test_unknown_is_built_in(client: TestClient, photos):
    who = unknown(client)
    assert [p["name"] for p in client.get("/api/people").json()] == ["You", "Unknown"]
    assert client.delete(f"/api/people/{who['id']}").status_code == 409
    assert client.patch(f"/api/people/{who['id']}", json={"name": "Nobody"}).status_code == 409
    assert client.patch(f"/api/people/{who['id']}", json={"kind": "animal"}).status_code == 409
    assert client.post("/api/people", json={"name": "unknown"}).status_code == 409
    # Drawing a box and picking Unknown adds another face (it never moves the last one).
    face = {"x": 0.1, "y": 0.1, "w": 0.2, "h": 0.2}
    client.put(f"/api/media/{photos[0]}/people/{who['id']}", json={"face": face})
    r = client.put(f"/api/media/{photos[0]}/people/{who['id']}", json={"face": {**face, "x": 0.6}})
    assert [p["face"]["x"] for p in r.json()["people"]] == [0.1, 0.6]
    # "Not Unknown" on the photo untags all of its unknown faces.
    body = {"ids": [photos[0]], "action": "remove_person", "person_id": who["id"]}
    assert client.post("/api/media/actions", json=body).json()["affected"] == 2
    # Unknown faces aren't counted as people in the metrics.
    client.put(f"/api/media/{photos[0]}/people/{who['id']}", json={"face": face})
    assert client.get("/api/metrics").json()["totals"]["people"] == 0


def test_cropped_copy_keeps_unknown_faces(client: TestClient, photos):
    find_faces(client, ids=[photos[0]])
    body = {"crop": {"left": 0, "top": 0, "right": 1, "bottom": 1}, "rotate": 90}
    r = client.post(f"/api/media/{photos[0]}/edit", json=body)
    assert r.status_code == 200, r.text
    people = r.json()["media"]["people"]
    assert [p["name"] for p in people] == ["Unknown", "Unknown"]
    assert unknown(client)["faces"] == 4


# ------------------------------------------------------------------ sending a path


@pytest.fixture
def path_client(no_ffmpeg: Settings, detector: FakeDetector):
    from phobos.web.app import create_app

    no_ffmpeg.detectors = {"faces": detector.url}
    no_ffmpeg.detector_input = "path"
    with TestClient(create_app(no_ffmpeg), base_url=LOCAL, headers={"X-Phobos": "1"}) as c:
        yield c


def test_a_local_detector_can_get_the_path_instead(
    path_client: TestClient, detector: FakeDetector, no_ffmpeg: Settings, src_dir: Path
):
    client = path_client
    # An upright JPEG: the server reads the original itself.
    plain = upload(client, make_image(src_dir / "plain.jpg"))
    r = client.post(f"/api/media/{plain}/detect")
    assert r.status_code == 200, r.text
    assert r.json()["sent"] == "path"
    [asked] = detector.requests
    item = client.get(f"/api/media/{plain}").json()
    assert asked == {
        "kind": "faces", "path": str(no_ffmpeg.library_dir / item["rel_path"]),
        "width": 64, "height": 48, "format": "JPEG",
    }  # fmt: skip
    assert [d["box"] for d in r.json()["items"]] == [
        approx(frac(LEFT_FACE)), approx(frac(RIGHT_FACE)),
    ]  # fmt: skip

    # Stored sideways (EXIF rotation) or in a format servers can't read: the upright
    # preview is sent instead, so the boxes still match the picture.
    turned = upload(client, make_image(src_dir / "turned.jpg", orientation=6))
    heic = upload(client, make_image(src_dir / "phone.heic"))
    for mid in (turned, heic):
        client.post(f"/api/media/{mid}/detect")
    turned_req, heic_req = detector.requests[1:]
    assert "/cache/previews/" in Path(turned_req["path"]).as_posix()
    assert (turned_req["width"], turned_req["height"], turned_req["format"]) == (48, 64, "WEBP")
    assert (heic_req["width"], heic_req["height"], heic_req["format"]) == (64, 48, "WEBP")

    # Finding faces works the same way.
    job = find_faces(client, ids=[plain, turned])
    assert (job["status"], job["faces"]) == ("done", 4)


def test_path_input_needs_a_local_detector():
    local = {"faces": "http://127.0.0.1:8010/detect"}
    remote = {"faces": "https://faces.example.com/detect"}
    assert Settings(detectors=local, detector_input="path").detector_sends_path("faces")
    assert Settings(detectors={"faces": "http://[::1]:8/d"}, detector_input="path")
    assert Settings(detectors={"faces": "http://localhost/d"}, detector_input="path")
    with pytest.raises(ValueError, match="only works with a detector on this computer"):
        Settings(detectors=remote, detector_input="path")
    # auto: the path exactly when the detector is local.
    assert Settings(detectors=local, detector_input="auto").detector_sends_path("faces")
    assert not Settings(detectors=remote, detector_input="auto").detector_sends_path("faces")
    assert not Settings(detectors=local).detector_sends_path("faces")  # image by default
    with pytest.raises(ValueError, match="detector_input must be"):
        Settings(detector_input="url")


def test_auto_sends_the_image_to_a_remote_detector(
    no_ffmpeg: Settings, detector: FakeDetector, src_dir: Path, monkeypatch
):
    from phobos import config
    from phobos.web.app import create_app

    # Pretend the fake server (really on 127.0.0.1) is somewhere else.
    monkeypatch.setattr(config, "is_local_url", lambda url: False)
    no_ffmpeg.detectors = {"faces": detector.url}
    no_ffmpeg.detector_input = "auto"
    with TestClient(create_app(no_ffmpeg), base_url=LOCAL, headers={"X-Phobos": "1"}) as c:
        mid = upload(c, make_image(src_dir / "a.jpg"))
        assert c.post(f"/api/media/{mid}/detect").json()["sent"] == "image"
    assert detector.requests[0]["type"] == "image/jpeg"
