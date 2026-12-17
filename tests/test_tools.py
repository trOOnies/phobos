"""Metrics, the cleanup tool (image analysis) and photo editing (crop)."""

from __future__ import annotations

import random
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from PIL import Image, ImageDraw

from conftest import make_image, make_mp4
from phobos import analysis, repo


def upload(client: TestClient, path: Path) -> int:
    with path.open("rb") as fh:
        r = client.post("/api/upload", files={"file": (path.name, fh)})
    assert r.status_code == 200, r.text
    assert r.json()["status"] == "imported", r.json()
    return r.json()["media_id"]


def textured(path: Path, size=(400, 300), box=None) -> Path:
    """A busy picture; with ``box`` it sits on a black background (like a screenshot)."""
    w, h = size
    img = Image.new("RGB", size, "black")
    x0, y0, x1, y1 = box or (0, 0, w, h)
    draw = ImageDraw.Draw(img)
    for x in range(x0, x1, 10):
        for y in range(y0, y1, 10):
            draw.rectangle((x, y, x + 9, y + 9), fill=(60 + x % 190, 80 + y % 170, 200))
    img.save(path, quality=95)
    return path


@pytest.fixture
def items(client: TestClient, src_dir: Path) -> dict[str, int]:
    return {
        "bordered": upload(client, textured(src_dir / "shot.jpg", box=(100, 100, 300, 200))),
        "plain": upload(client, textured(src_dir / "plain.jpg")),
        "black": upload(client, make_image(src_dir / "black.png", color="black", model=None)),
        "clip": upload(client, make_mp4(src_dir / "clip.mp4", duration=1.2)),
    }


def analyse_all(client: TestClient) -> None:
    for _ in range(20):
        r = client.post("/api/analysis/run").json()
        if r["remaining"] == 0:
            return
    raise AssertionError("analysis never finished")


def category(client: TestClient, name: str, **params) -> list[int]:
    r = client.get(f"/api/cleanup/{name}", params=params)
    assert r.status_code == 200, r.text
    return [i["media"]["id"] for i in r.json()["items"]]


def test_analysis_finds_black_borders_and_blank_shots(client: TestClient, items):
    summary = client.get("/api/cleanup").json()
    assert summary["analysis"] == {"pending": 3, "total": 3}  # photos only
    analyse_all(client)
    assert client.get("/api/cleanup").json()["analysis"]["pending"] == 0

    assert category(client, "croppable") == [items["bordered"]]
    crop = client.get("/api/cleanup/croppable").json()["items"][0]["analysis"]["crop"]
    assert crop == pytest.approx(
        {"left": 0.25, "top": 1 / 3, "right": 0.75, "bottom": 2 / 3}, abs=0.02
    )
    assert category(client, "blank") == [items["black"]]
    assert category(client, "broken") == []
    assert category(client, "short") == [items["clip"]]
    # every photo here is tiny
    assert set(category(client, "lowres")) == {items["bordered"], items["plain"], items["black"]}
    counts = {c["id"]: c["count"] for c in client.get("/api/cleanup").json()["categories"]}
    assert counts["croppable"] == 1
    assert counts["largest"] == 4
    assert client.get("/api/cleanup/nonsense").status_code == 404

    # per-item analysis is cached and matches
    one = client.get(f"/api/media/{items['bordered']}/analysis").json()
    assert one["crop"] == pytest.approx(crop)
    assert client.get(f"/api/media/{items['clip']}/analysis").status_code == 400


@pytest.mark.parametrize("workers", [1, 4])
def test_several_photos_are_checked_at_once(client: TestClient, src_dir: Path, workers):
    lib = client.app.state.library
    lib.settings.analysis_workers = workers
    ids = [upload(client, textured(src_dir / "bordered.jpg", box=(100, 100, 300, 200)))]
    ids += [upload(client, post_screenshot(src_dir / f"post{i}.png", picture((800, 800), i), 1080))
            for i in range(6)]  # fmt: skip
    ids.append(upload(client, make_image(src_dir / "black.png", color="black", model=None)))
    # A time budget that's already up still finishes what was started, and makes progress.
    first = lib.analyze_pending(budget_s=0)
    assert first["analyzed"] >= 1 and first["analyzed"] + first["remaining"] == len(ids)
    assert lib.analyze_pending(budget_s=60) == {"analyzed": first["remaining"], "remaining": 0}

    # Every photo got its own result, the same as checking it on its own.
    for media_id in ids:
        item = client.get(f"/api/media/{media_id}").json()
        got = client.get(f"/api/media/{media_id}/analysis").json()
        want = analysis.analyze_image(lib.settings.library_dir / item["rel_path"])
        assert (got["crop"] is None, got["post"] is None) == (want.crop is None, want.post is None)
        assert got["stddev"] == want.stddev
    assert set(category(client, "post")) == set(ids[1:7])


def test_size_categories(client: TestClient, items, no_ffmpeg):
    sizes = {i: client.get(f"/api/media/{i}").json()["size"] for i in items.values()}
    largest = category(client, "largest")
    assert largest == sorted(sizes, key=lambda i: -sizes[i])
    assert category(client, "small", small_kb=1) == sorted(
        [i for i, s in sizes.items() if s < 1024], key=lambda i: sizes[i]
    )
    assert category(client, "empty") == []

    # an empty file that made it into the index (e.g. a copy that never finished)
    empty = no_ffmpeg.library_dir / "2020" / "01" / "empty.jpg"
    empty.parent.mkdir(parents=True)
    empty.touch()
    lib = client.app.state.library
    with lib.conn() as conn:
        empty_id = repo.insert_media(conn, {
            "sha256": "0" * 64, "kind": "image", "rel_path": "2020/01/empty.jpg",
            "original_name": "empty.jpg", "mime": "image/jpeg", "size": 0,
            "taken_at": "2020-01-01T00:00:00", "taken_at_source": "file",
            "imported_at": repo.now_iso(),
        })  # fmt: skip
    assert category(client, "empty") == [empty_id]
    assert empty_id not in category(client, "small", small_kb=1)
    # trashed items are left out
    client.post("/api/media/actions", json={"ids": [empty_id], "action": "trash"})
    assert category(client, "empty") == []


def test_broken_file(client: TestClient, src_dir: Path, no_ffmpeg):
    good = upload(client, textured(src_dir / "a.jpg"))
    path = no_ffmpeg.library_dir / client.get(f"/api/media/{good}").json()["rel_path"]
    path.write_bytes(b"not really a jpeg")
    analyse_all(client)
    assert category(client, "broken") == [good]
    assert client.get(f"/api/media/{good}/analysis").json()["error"]


def test_metrics(client: TestClient, items):
    aid = client.post("/api/albums", json={"name": "A"}).json()["id"]
    client.post(
        "/api/media/actions",
        json={"ids": [items["plain"]], "action": "add_to_album", "album_id": aid},
    )
    client.post("/api/media/actions", json={"ids": [items["black"]], "action": "trash"})
    m = client.get("/api/metrics").json()
    t = m["totals"]
    assert (t["photos"], t["videos"], t["trash"], t["in_albums"], t["albums"]) == (2, 1, 1, 1, 1)
    assert t["photo_bytes"] > 0 and t["trash_bytes"] > 0
    assert [y["year"] for y in m["by_year"]] and sum(
        y["photos"] + y["videos"] for y in m["by_year"]
    ) == 3
    assert {r["mime"] for r in m["by_type"]} == {"image/jpeg", "video/mp4"}
    assert m["disk"]["total"] > 0
    assert m["date_sources"]


# ------------------------------------------------------------------ editing


def test_crop_replace_keeps_details_and_trashes_original(client: TestClient, items, no_ffmpeg):
    src = items["bordered"]
    aid = client.post("/api/albums", json={"name": "Shots"}).json()["id"]
    client.post(
        "/api/media/actions", json={"ids": [src], "action": "add_to_album", "album_id": aid}
    )
    client.patch(f"/api/albums/{aid}", json={"cover_media_id": src})
    client.patch(f"/api/media/{src}", json={"favorite": True, "description": "hi", "tags": ["x"],
                                            "taken_at": "2019-03-04T05:06:07"})  # fmt: skip

    r = client.post(f"/api/media/{src}/edit", json={
        "crop": {"left": 0.25, "top": 1 / 3, "right": 0.75, "bottom": 2 / 3}, "mode": "replace",
    })  # fmt: skip
    assert r.status_code == 200, r.text
    body = r.json()
    new = body["media"]
    assert body["replaced"] == src
    assert (new["width"], new["height"]) == (200, 100)
    assert new["original_name"] == "shot_cropped.jpg"
    assert new["taken_at"] == "2019-03-04T05:06:07"
    assert new["taken_at_source"] == "manual"
    assert new["favorite"] is True and new["description"] == "hi" and new["tags"] == ["x"]
    assert [a["id"] for a in new["albums"]] == [aid]
    assert client.get(f"/api/albums/{aid}").json()["cover_id"] == new["id"]
    assert client.get(f"/api/media/{src}").json()["deleted_at"]  # original in the trash, on disk
    assert (no_ffmpeg.library_dir / client.get(f"/api/media/{src}").json()["rel_path"]).exists()
    with Image.open(no_ffmpeg.library_dir / new["rel_path"]) as im:
        assert im.size == (200, 100)

    # editing a trashed photo is refused
    again = client.post(
        f"/api/media/{src}/edit", json={"crop": {"left": 0, "top": 0, "right": 0.5, "bottom": 0.5}}
    )
    assert again.status_code == 400


def test_crop_copy_respects_orientation(client: TestClient, src_dir: Path):
    # 64x48 pixels stored sideways (EXIF orientation 6): upright it is 48 wide, 64 tall
    mid = upload(client, make_image(src_dir / "turned.jpg", orientation=6))
    r = client.post(
        f"/api/media/{mid}/edit", json={"crop": {"left": 0, "top": 0, "right": 1, "bottom": 0.5}}
    )
    assert r.status_code == 200, r.text
    new = r.json()["media"]
    assert r.json()["replaced"] is None
    assert (new["width"], new["height"]) == (48, 32)
    assert client.get(f"/api/media/{mid}").json()["deleted_at"] is None  # copy: original stays


@pytest.mark.parametrize(
    ("crop", "status"),
    [
        ({"left": 0, "top": 0, "right": 1, "bottom": 1}, 400),  # nothing to change
        ({"left": 0.6, "top": 0, "right": 0.5, "bottom": 1}, 400),  # inside out
        ({"left": 0, "top": 0, "right": 1.5, "bottom": 1}, 422),  # outside the picture
        ({"left": 0, "top": 0, "right": 0.01, "bottom": 0.01}, 400),  # too small
    ],
)
def test_crop_validation(client: TestClient, items, crop, status):
    r = client.post(f"/api/media/{items['plain']}/edit", json={"crop": crop})
    assert r.status_code == status, r.text


FULL = {"left": 0, "top": 0, "right": 1, "bottom": 1}


def quadrants(path: Path, size=(80, 40)) -> Path:
    """Red top-left quarter, the rest white: shows where a rotation or flip put the corner."""
    w, h = size
    img = Image.new("RGB", size, "white")
    ImageDraw.Draw(img).rectangle((0, 0, w // 2 - 1, h // 2 - 1), fill="red")
    img.save(path, quality=95)
    return path


def red_corner(settings, media: dict) -> str:
    """Which corner of an edited photo is red: "tl", "tr", "bl" or "br"."""
    with Image.open(settings.library_dir / media["rel_path"]) as im:
        w, h = im.size
        corners = {"tl": (2, 2), "tr": (w - 3, 2), "bl": (2, h - 3), "br": (w - 3, h - 3)}
        for name, xy in corners.items():
            r, g, _ = im.convert("RGB").getpixel(xy)
            if r > 200 and g < 80:
                return name
    raise AssertionError("no red corner")


@pytest.mark.parametrize(
    ("turn", "expected"),
    [
        ({"rotate": 90}, ((40, 80), "tr")),
        ({"rotate": 180}, ((80, 40), "br")),
        ({"rotate": 270}, ((40, 80), "bl")),
        ({"flip": True}, ((80, 40), "tr")),
        ({"rotate": 90, "flip": True}, ((40, 80), "tl")),  # flipped after turning
    ],
)
def test_rotate_and_flip(client: TestClient, src_dir: Path, no_ffmpeg, turn, expected):
    size, corner = expected
    mid = upload(client, quadrants(src_dir / "q.jpg"))
    r = client.post(f"/api/media/{mid}/edit", json={"crop": FULL, **turn})
    assert r.status_code == 200, r.text  # the whole picture is fine when it's turned
    new = r.json()["media"]
    assert (new["width"], new["height"]) == size
    assert new["original_name"] == "q_edited.jpg"
    assert red_corner(no_ffmpeg, new) == corner


def test_straighten_keeps_the_canvas_and_crops_inside(client: TestClient, src_dir: Path):
    mid = upload(client, textured(src_dir / "tilted.jpg"))  # 400 x 300
    box = {"left": 0.2, "top": 0.2, "right": 0.8, "bottom": 0.8}
    r = client.post(f"/api/media/{mid}/edit", json={"crop": box, "angle": 7.5, "rotate": 90})
    assert r.status_code == 200, r.text
    new = r.json()["media"]
    assert (new["width"], new["height"]) == (180, 240)  # 60% of the turned 300 x 400
    for angle in (-45.5, 46):
        bad = client.post(f"/api/media/{mid}/edit", json={"crop": box, "angle": angle})
        assert bad.status_code == 422
    off_quarter = client.post(f"/api/media/{mid}/edit", json={"crop": box, "rotate": 45})
    assert off_quarter.status_code == 422


def test_turn_moves_points_and_faces():
    size = (400, 200)
    assert repo.Turn(90).point(0, 0, size) == pytest.approx((1, 0))
    assert repo.Turn(270).point(0, 0, size) == pytest.approx((0, 1))
    assert repo.Turn(0, True).point(0.25, 0.5, size) == pytest.approx((0.75, 0.5))
    # The centre stays where it is.
    assert repo.Turn(angle=30).point(0.5, 0.5, size) == pytest.approx((0.5, 0.5))
    # 90 degrees clockwise on a square: the right-middle point goes to the bottom-middle.
    assert repo.Turn(angle=90).point(1, 0.5, (100, 100)) == pytest.approx((0.5, 1))
    face = {"x": 0.1, "y": 0.2, "w": 0.2, "h": 0.3}
    assert repo.Turn(90).face(face, size) == pytest.approx({"x": 0.5, "y": 0.1, "w": 0.3, "h": 0.2})
    assert repo.Turn().identity and not repo.Turn(angle=0.5).identity and repo.Turn(360).identity


def test_crop_refuses_videos_and_gifs(client: TestClient, items, src_dir: Path):
    box = {"left": 0, "top": 0, "right": 0.5, "bottom": 0.5}
    assert client.post(f"/api/media/{items['clip']}/edit", json={"crop": box}).status_code == 400
    gif = src_dir / "anim.gif"
    Image.new("RGB", (40, 40), "blue").save(gif)
    gid = upload(client, gif)
    assert client.post(f"/api/media/{gid}/edit", json={"crop": box}).status_code == 400
    assert client.post("/api/media/424242/edit", json={"crop": box}).status_code == 404


# ------------------------------------------------------------------ several screens


def screen(size: tuple[int, int], seed: int) -> Image.Image:
    """A made-up desktop: wallpaper, a few windows and a taskbar."""
    rnd = random.Random(seed)
    w, h = size
    img = Image.new("RGB", size, tuple(rnd.randrange(40, 220) for _ in range(3)))
    draw = ImageDraw.Draw(img)
    for _ in range(12):
        x, y = rnd.randrange(w), rnd.randrange(h)
        box = (x, y, x + rnd.randrange(100, w // 2), y + rnd.randrange(80, h // 2))
        draw.rectangle(box, fill=tuple(rnd.randrange(256) for _ in range(3)))
    draw.rectangle((0, h - 40, w, h), fill=(30, 30, 40))
    return img


def desktop(path: Path, size: tuple[int, int], screens: list[tuple[tuple[int, int], Image.Image]]):
    """A screenshot of all monitors: black where none of them is."""
    img = Image.new("RGB", size, "black")
    for at, shot in screens:
        img.paste(shot, at)
    img.save(path)
    return path


FHD, QHD = (1920, 1080), (2560, 1440)
SCREENSHOTS = {
    "smaller monitor on the left, bottoms lined up": (
        (4480, 1440),
        [((0, 360), FHD), ((1920, 0), QHD)],
        [(0, 0.25, 0.429, 1), (0.429, 0, 1, 1)],
    ),
    "smaller monitor on the right, tops lined up": (
        (4480, 1440),
        [((0, 0), QHD), ((2560, 0), FHD)],
        [(0, 0, 0.571, 1), (0.571, 0, 1, 0.75)],
    ),
    "laptop, monitor and a portrait monitor": (
        (4366, 1920),
        [((0, 1000), (1366, 768)), ((1366, 500), FHD), ((3286, 0), (1080, 1920))],
        [(0, 0.521, 0.313, 0.921), (0.313, 0.26, 0.753, 0.823), (0.753, 0, 1, 1)],
    ),
    "one above the other": (
        (2560, 2520),
        [((320, 0), FHD), ((0, 1080), QHD)],
        [(0.125, 0, 0.875, 0.429), (0, 0.429, 1, 1)],
    ),
    "two of the same size": (
        (3840, 1080),
        [((0, 0), FHD), ((1920, 0), FHD)],
        [(0, 0, 0.5, 1), (0.5, 0, 1, 1)],
    ),
    "three of the same size": (
        (5760, 1080),
        [((0, 0), FHD), ((1920, 0), FHD), ((3840, 0), FHD)],
        [(0, 0, 1 / 3, 1), (1 / 3, 0, 2 / 3, 1), (2 / 3, 0, 1, 1)],
    ),
}


@pytest.mark.parametrize("name", SCREENSHOTS)
def test_finds_the_screens_in_a_screenshot_of_several_monitors(tmp_path: Path, name):
    size, placed, expected = SCREENSHOTS[name]
    shots = [(at, screen(s, i)) for i, (at, s) in enumerate(placed)]
    found = analysis.analyze_image(desktop(tmp_path / "shot.png", size, shots)).screens
    assert found is not None
    assert len(found) == len(expected)
    for got, want in zip(found, expected, strict=True):
        assert got == pytest.approx(want, abs=0.01)


def test_one_screen_is_not_several(tmp_path: Path):
    def screens(size, placed):
        return analysis.analyze_image(desktop(tmp_path / "x.png", size, placed)).screens

    assert screens(FHD, [((0, 0), screen(FHD, 1))]) is None
    # A black panel in a corner isn't a missing monitor.
    assert screens(FHD, [((0, 0), screen(FHD, 1)), ((0, 0), Image.new("RGB", (800, 400)))]) is None
    # One very wide monitor, with nothing splitting it in the middle.
    assert screens((3840, 1080), [((0, 0), screen((3840, 1080), 2))]) is None
    # A picture on a black background is for "Black borders".
    a = analysis.analyze_image(
        desktop(tmp_path / "y.png", FHD, [((400, 200), screen((1100, 680), 3))])
    )
    assert (a.crop is not None, a.screens) == (True, None)


def test_several_screens_cleanup(client: TestClient, src_dir: Path):
    size, placed, expected = SCREENSHOTS["smaller monitor on the left, bottoms lined up"]
    shots = [(at, screen(s, i)) for i, (at, s) in enumerate(placed)]
    shot = upload(client, desktop(src_dir / "desktop.png", size, shots))
    # The same picture from a camera is a panorama, not a screenshot.
    pano_path = src_dir / "pano.jpg"
    Image.open(src_dir / "desktop.png").save(
        pano_path, exif=Image.open(make_image(src_dir / "cam.jpg")).getexif().tobytes()
    )
    upload(client, pano_path)
    analyse_all(client)

    assert category(client, "screens") == [shot]
    got = client.get("/api/cleanup/screens").json()["items"][0]["analysis"]["screens"]
    sides = ("left", "top", "right", "bottom")
    assert [tuple(s[k] for k in sides) for s in got] == [
        pytest.approx(box, abs=0.01) for box in expected
    ]
    assert client.get(f"/api/media/{shot}/analysis").json()["screens"] == got

    # Keeping one screen: the cropped photo is just that monitor, and isn't listed any more.
    r = client.post(f"/api/media/{shot}/edit", json={"crop": got[1], "mode": "replace"})
    assert r.status_code == 200, r.text
    new = r.json()["media"]
    assert (new["width"], new["height"]) == pytest.approx(QHD, abs=8)
    analyse_all(client)
    assert category(client, "screens") == []


# ------------------------------------------------------------------ a post


def picture(size: tuple[int, int], seed: int) -> Image.Image:
    """A made-up photo, bright enough to stand out from a black app (a dark photo in dark
    mode, or a white one in light mode, has no edge to find)."""
    rnd = random.Random(seed)
    w, h = size
    img = Image.new("RGB", size, tuple(rnd.randrange(80, 200) for _ in range(3)))
    draw = ImageDraw.Draw(img)
    for _ in range(30):
        x, y = rnd.randrange(w), rnd.randrange(h)
        box = (x, y, x + rnd.randrange(40, w // 2), y + rnd.randrange(40, h // 2))
        draw.ellipse(box, fill=tuple(rnd.randrange(70, 220) for _ in range(3)))
    return img


def post_screenshot(
    path: Path, picture: Image.Image, post_h: int, bg="black", *, fg=(240, 240, 240), top=420
) -> Path:
    """A phone screenshot of a post: a header, the picture across the whole width, then
    buttons and a caption."""
    w, h = 1080, 2400
    img = Image.new("RGB", (w, h), bg)
    draw = ImageDraw.Draw(img)
    for y in range(120, top - 60, 50):
        draw.rectangle((40, y, 40 + (y * 37) % 800 + 100, y + 24), fill=fg)
    img.paste(picture.resize((w, post_h)), (0, top))
    below = top + post_h + 30
    for x in range(40, 400, 110):
        draw.ellipse((x, below, x + 60, below + 60), outline=fg, width=6)
    for y in range(below + 120, h - 160, 50):
        draw.rectangle((40, y, 40 + (y * 53) % 900 + 100, y + 24), fill=fg)
    img.save(path, quality=85)
    return path


POSTS = {
    "beige square on black": (Image.new("RGB", (10, 10), (225, 210, 180)), 1080, "black"),
    "busy 4:5 on black": (picture((800, 1000), 7), 1350, "black"),
    "busy square on white": (picture((800, 800), 8), 1080, "white"),
    "wide (1.91:1) on white": (picture((955, 500), 9), 565, "white"),
}


@pytest.mark.parametrize("name", POSTS)
@pytest.mark.parametrize("ext", ["png", "jpg"])
def test_finds_the_picture_in_a_screenshot_of_a_post(tmp_path: Path, name, ext):
    picture, post_h, bg = POSTS[name]
    fg = (20, 20, 20) if bg == "white" else (240, 240, 240)
    path = post_screenshot(tmp_path / f"post.{ext}", picture, post_h, bg, fg=fg)
    found = analysis.analyze_image(path).post
    assert found == pytest.approx((0, 420 / 2400, 1, (420 + post_h) / 2400), abs=0.005)


def test_what_is_not_a_post(tmp_path: Path):
    def post(img: Image.Image):
        img.save(tmp_path / "x.png")
        return analysis.analyze_image(tmp_path / "x.png")

    assert post(screen(FHD, 1)).post is None
    assert post(Image.open(textured(tmp_path / "t.jpg"))).post is None
    # The colour changes back to something else below: not the app around a post.
    img = Image.open(post_screenshot(tmp_path / "p.png", picture((800, 800), 2), 1080))
    ImageDraw.Draw(img).rectangle((0, 1500, 1080, 2400), fill=(0, 90, 200))
    assert post(img).post is None
    # Too tall for a post: an app's header and footer around its content.
    img = Image.open(post_screenshot(tmp_path / "q.png", picture((500, 800), 3), 1800, top=300))
    assert post(img).post is None
    # Just a picture on a black background is for "Black borders".
    img = Image.new("RGB", (1080, 2400))
    img.paste(picture((1080, 1080), 4), (0, 660))
    assert (post(img).crop is not None, post(img).post) == (True, None)


def test_posts_cleanup(client: TestClient, src_dir: Path):
    shot = upload(client, post_screenshot(src_dir / "post.png", picture((800, 800), 1), 1080))
    letterboxed = Image.new("RGB", (1080, 2400))
    letterboxed.paste(picture((1080, 1080), 4), (0, 660))
    letterboxed.save(src_dir / "letterboxed.png")
    boxed = upload(client, src_dir / "letterboxed.png")
    analyse_all(client)

    assert category(client, "post") == [shot]
    # Dark mode leaves black around the post too, but cropping that keeps the app's text:
    # it's listed only as a post. A picture alone on black is a black border.
    assert category(client, "croppable") == [boxed]
    assert client.get("/api/cleanup").json()["categories"][0]["count"] == 1
    got = client.get("/api/cleanup/post").json()["items"][0]["analysis"]["post"]
    assert got == pytest.approx(
        {"left": 0, "top": 420 / 2400, "right": 1, "bottom": 1500 / 2400}, abs=0.005
    )
    assert client.get(f"/api/media/{shot}/analysis").json()["post"] == got

    # Keeping the picture: the cropped photo is just the post, and isn't listed any more.
    r = client.post(f"/api/media/{shot}/edit", json={"crop": got, "mode": "replace"})
    assert r.status_code == 200, r.text
    new = r.json()["media"]
    assert (new["width"], new["height"]) == pytest.approx((1080, 1080), abs=8)
    analyse_all(client)
    assert category(client, "post") == []


# ------------------------------------------------------------------ space deleted and saved


def savings(client: TestClient) -> dict:
    return client.get("/api/metrics").json()["savings"]


def act(client: TestClient, ids: list[int], action: str, **extra):
    r = client.post("/api/media/actions", json={"ids": ids, "action": action, **extra})
    assert r.status_code == 200, r.text
    return r


def test_savings_count_cleanup_deletions_once_the_trash_is_emptied(client: TestClient, items):
    size = {k: client.get(f"/api/media/{i}").json()["size"] for k, i in items.items()}
    assert savings(client) == {
        "freed": {"items": 0, "bytes": 0}, "pending": {"items": 0, "bytes": 0},
        "since": None, "by_category": [],
        "deleted": {"items": 0, "bytes": 0, "since": None},
    }  # fmt: skip

    act(client, [items["black"]], "trash", reason="blank")
    act(client, [items["clip"]], "trash", reason="short")
    act(client, [items["plain"]], "trash")  # by hand: not Clean up's doing
    s = savings(client)
    assert s["freed"] == {"items": 0, "bytes": 0}  # nothing is off the disk yet
    assert s["pending"] == {"items": 2, "bytes": size["black"] + size["clip"]}
    assert [c["id"] for c in s["by_category"]] == ["blank", "short"]  # in CLEANUP order
    assert s["by_category"][0]["label"] == "Blank or black shots"

    # restoring takes it off the count; trashing it again by hand doesn't bring it back
    act(client, [items["clip"]], "restore")
    act(client, [items["clip"]], "trash")
    assert savings(client)["pending"] == {"items": 1, "bytes": size["black"]}

    assert client.delete("/api/trash").json()["affected"] == 3
    s = savings(client)
    assert s["freed"] == {"items": 1, "bytes": size["black"]}
    assert s["pending"] == {"items": 0, "bytes": 0}
    assert s["since"]
    assert s["by_category"] == [{
        "id": "blank", "label": "Blank or black shots",
        "freed": {"items": 1, "bytes": size["black"]}, "pending": {"items": 0, "bytes": 0},
    }]  # fmt: skip
    # Storage deleted counts everything that left the disk, Clean up or not.
    total = size["black"] + size["plain"] + size["clip"]
    assert (s["deleted"]["items"], s["deleted"]["bytes"]) == (3, total)
    assert s["deleted"]["since"]

    # Both keep adding up: emptying the trash again doesn't start them over.
    act(client, [items["bordered"]], "trash", reason="croppable")
    client.delete("/api/trash")
    s = savings(client)
    assert s["freed"]["items"] == 2
    assert s["deleted"]["items"] == 4


def test_savings_of_a_cleanup_crop_are_net_of_the_new_copy(client: TestClient, items):
    src = items["bordered"]
    before = client.get(f"/api/media/{src}").json()["size"]
    r = client.post(f"/api/media/{src}/edit", json={
        "crop": {"left": 0.25, "top": 1 / 3, "right": 0.75, "bottom": 2 / 3},
        "mode": "replace", "reason": "croppable",
    })  # fmt: skip
    assert r.status_code == 200, r.text
    after = r.json()["media"]["size"]
    assert savings(client)["pending"] == {"items": 1, "bytes": before - after}

    act(client, [src], "purge")
    s = savings(client)
    assert s["freed"] == {"items": 1, "bytes": before - after}
    assert (s["deleted"]["items"], s["deleted"]["bytes"]) == (1, before)  # the whole file
    assert s["by_category"][0]["id"] == "croppable"

    # an edit outside Clean up doesn't count
    plain = items["plain"]
    client.post(f"/api/media/{plain}/edit", json={
        "crop": {"left": 0, "top": 0, "right": 0.5, "bottom": 0.5}, "mode": "replace",
    })  # fmt: skip
    assert savings(client)["pending"] == {"items": 0, "bytes": 0}


def test_savings_ignore_files_already_missing(client: TestClient, items, no_ffmpeg):
    gone = client.get(f"/api/media/{items['black']}").json()
    (no_ffmpeg.library_dir / gone["rel_path"]).unlink()
    act(client, [gone["id"]], "trash", reason="blank")
    act(client, [gone["id"]], "purge")
    assert savings(client)["freed"] == {"items": 1, "bytes": 0}


def test_savings_reason_must_be_a_cleanup_category(client: TestClient, items):
    r = client.post(
        "/api/media/actions", json={"ids": [items["black"]], "action": "trash", "reason": "nope"}
    )
    assert r.status_code == 422
    r = client.post(f"/api/media/{items['plain']}/edit", json={
        "crop": {"left": 0, "top": 0, "right": 0.5, "bottom": 0.5}, "mode": "replace",
        "reason": "nope",
    })  # fmt: skip
    assert r.status_code == 422
    assert not client.get(f"/api/media/{items['plain']}").json()["deleted_at"]
