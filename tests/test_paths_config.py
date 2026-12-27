from __future__ import annotations

import os
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

from phobos import paths
from phobos.config import Settings, is_windows_mount, load_settings
from phobos.paths import (
    iter_media_files,
    library_rel_path,
    media_kind,
    mime_type,
    normalize_input_path,
    to_windows_path,
)


@pytest.fixture
def wsl(monkeypatch):
    monkeypatch.setattr(paths, "WINDOWS", False)


@pytest.fixture
def windows(monkeypatch):
    monkeypatch.setattr(paths, "WINDOWS", True)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (r"C:\Users\me\Pictures", "/mnt/c/Users/me/Pictures"),
        (r'"D:\Fotos\Viaje 2024\"', "/mnt/d/Fotos/Viaje 2024"),
        ("e:/camera/DCIM", "/mnt/e/camera/DCIM"),
        ("C:\\", "/mnt/c"),
        ("/mnt/c/Users/me", "/mnt/c/Users/me"),
        ("  /home/me/pics  ", "/home/me/pics"),
    ],
)
def test_normalize_input_path(wsl, raw, expected):
    assert normalize_input_path(raw) == Path(expected)


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (r"C:\Users\me\Pictures", r"C:\Users\me\Pictures"),
        (r'"D:\Fotos\Viaje 2024\"', r"D:\Fotos\Viaje 2024"),
        ("e:/camera/DCIM", r"E:\camera\DCIM"),
        ("C:", "C:\\"),  # not the current folder of the drive
        ("C:\\", "C:\\"),
        (r"\\nas\photos\2024", r"\\nas\photos\2024"),
    ],
)
def test_normalize_input_path_on_windows(windows, raw, expected):
    assert str(normalize_input_path(raw)) == expected


def test_normalize_input_path_expands_home():
    assert normalize_input_path("~/x") == Path.home() / "x"


def test_normalize_input_path_rejects_empty():
    with pytest.raises(ValueError):
        normalize_input_path("  ")


def test_to_windows_path(wsl):
    assert to_windows_path(Path("/mnt/d/Photos/2024")) == r"D:\Photos\2024"
    assert (
        to_windows_path(Path("/home/me/Phobos"), "Ubuntu")
        == r"\\wsl.localhost\Ubuntu\home\me\Phobos"
    )
    assert to_windows_path(Path("/home/me/Phobos"), None) is None


def test_to_windows_path_on_windows(windows):
    assert to_windows_path(Path("/mnt/d/Photos"), "Ubuntu") is None  # it already is one


def test_media_kind_and_mime():
    assert media_kind("a.JPG") == "image"
    assert media_kind("clip.MOV") == "video"
    assert media_kind("notes.txt") is None
    assert mime_type("x.heic") == "image/heic"
    assert mime_type("x.mov") == "video/mp4"  # so Firefox/Chromium will try to play it
    assert mime_type("x.unknown") == "application/octet-stream"


def test_library_rel_path():
    rel = library_rel_path(datetime(2024, 7, 15, 14, 30, 12), "ab12cd34ef" + "0" * 54, ".JPG")
    assert rel == "2024/07/20240715_143012_ab12cd34.jpg"


def test_iter_media_files_skips_hidden_and_unsupported(tmp_path):
    for rel in ["a.jpg", "sub/b.mp4", ".hidden/c.jpg", "sub/.d.jpg", "notes.txt", "sub/deep/e.png"]:
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"x")
    found = sorted(p.relative_to(tmp_path).as_posix() for p in iter_media_files(tmp_path))
    assert found == ["a.jpg", "sub/b.mp4", "sub/deep/e.png"]
    flat = [p.name for p in iter_media_files(tmp_path, recursive=False)]
    assert flat == ["a.jpg"]
    assert list(iter_media_files(tmp_path / "a.jpg")) == [tmp_path / "a.jpg"]


def test_iter_media_files_skip_dir(tmp_path):
    (tmp_path / "lib").mkdir()
    (tmp_path / "lib" / "x.jpg").write_bytes(b"x")
    (tmp_path / "y.jpg").write_bytes(b"x")
    found = [p.name for p in iter_media_files(tmp_path, skip=(tmp_path / "lib",))]
    assert found == ["y.jpg"]
    assert list(iter_media_files(tmp_path / "lib")) == [tmp_path / "lib" / "x.jpg"]
    (tmp_path / "lib" / "in").mkdir()
    (tmp_path / "lib" / "in" / "z.jpg").write_bytes(b"x")
    assert list(iter_media_files(tmp_path / "lib" / "in", skip=(tmp_path / "lib",))) == []


def test_iter_media_files_skips_the_recycle_bin(tmp_path):
    for rel in ["$RECYCLE.BIN/S-1/$R1.jpg", "System Volume Information/x.jpg", "Trip/y.jpg"]:
        (tmp_path / rel).parent.mkdir(parents=True)
        (tmp_path / rel).write_bytes(b"x")
    assert [p.name for p in iter_media_files(tmp_path)] == ["y.jpg"]


@pytest.mark.skipif(os.name != "nt", reason="only Windows has hidden attributes")
def test_hidden_folders_of_windows(tmp_path):
    for rel in ["AppData/cache/thumb.jpg", "Trip/y.jpg", "Trip/hidden.jpg"]:
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / rel).write_bytes(b"x")
    for rel in ("AppData", "Trip/hidden.jpg"):
        subprocess.run(["attrib", "+h", str(tmp_path / rel)], check=True)
    assert [p.name for p in iter_media_files(tmp_path)] == ["y.jpg"]
    assert [d["name"] for d in paths.list_folder(tmp_path)["dirs"]] == ["Trip"]


@pytest.mark.skipif(os.name != "nt", reason="needs the drives of Windows")
def test_windows_drives():
    assert "C:\\" in paths._windows_drives()


def test_import_leaves_the_library_and_the_cache_out(library, tmp_path):
    for folder in ("library", "data/cache", "photos"):
        (tmp_path / folder).mkdir(parents=True, exist_ok=True)
        (tmp_path / folder / "x.jpg").write_bytes(b"x")
    found = [p.parent.name for p in library.iter_import_candidates(tmp_path)]
    assert found == ["photos"]


def test_data_folder(monkeypatch, tmp_path):
    monkeypatch.setattr(paths, "WINDOWS", True)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "Local"))
    assert Settings().data_dir == (tmp_path / "Local" / "phobos").resolve()
    monkeypatch.setattr(paths, "WINDOWS", False)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "share"))
    assert Settings().data_dir == (tmp_path / "share" / "phobos").resolve()


def test_load_settings_from_yaml(tmp_path, monkeypatch):
    monkeypatch.delenv("PHOBOS_LIBRARY_DIR", raising=False)
    monkeypatch.delenv("PHOBOS_DATA_DIR", raising=False)
    cfg = tmp_path / "config.yaml"
    cfg.write_text(f"library_dir: {tmp_path}/lib\nport: 9000\nimport_workers: 8\n")
    s = load_settings(cfg)
    assert s.library_dir == tmp_path / "lib"
    assert s.port == 9000
    assert s.import_workers == 8
    assert s.db_path == s.data_dir / "phobos.db"


def test_load_settings_env_and_overrides(tmp_path, monkeypatch):
    monkeypatch.setenv("PHOBOS_CONFIG", str(tmp_path / "missing-is-not-used.yaml"))
    monkeypatch.delenv("PHOBOS_CONFIG")
    monkeypatch.setenv("PHOBOS_LIBRARY_DIR", str(tmp_path / "envlib"))
    monkeypatch.setenv("PHOBOS_DATA_DIR", str(tmp_path / "envdata"))
    monkeypatch.setattr("phobos.config.DEFAULT_CONFIG_PATH", tmp_path / "nope.yaml")
    s = load_settings(port=1234, host=None)
    assert s.library_dir == tmp_path / "envlib"
    assert s.data_dir == tmp_path / "envdata"
    assert s.port == 1234
    assert s.host == "127.0.0.1"


def test_analysis_workers(tmp_path, monkeypatch):
    def workers(n):
        return Settings(
            library_dir=tmp_path, data_dir=tmp_path, analysis_workers=n
        ).analysis_workers

    assert workers(3) == 3
    assert workers(1) == 1
    monkeypatch.setattr("phobos.config.os.cpu_count", lambda: 4)
    assert workers(0) == 4  # automatic: one per core...
    monkeypatch.setattr("phobos.config.os.cpu_count", lambda: 32)
    assert workers(0) == 8  # ... up to 8
    monkeypatch.setattr("phobos.config.os.cpu_count", lambda: None)
    assert workers(0) == 1
    for bad in (-1, 2.5, "4", True):
        with pytest.raises(ValueError, match="analysis_workers"):
            workers(bad)


def test_load_settings_rejects_unknown_keys(tmp_path):
    cfg = tmp_path / "config.yaml"
    cfg.write_text("libary_dir: /typo\n")
    with pytest.raises(ValueError, match="unknown settings"):
        load_settings(cfg)


def test_warnings_for_windows_mounts(wsl, tmp_path):
    s = Settings(library_dir="/mnt/d/Photos", data_dir="/mnt/c/phobos", ffmpeg="x", ffprobe="y")
    text = " ".join(s.warnings())
    assert "data_dir" in text
    assert "library_dir" in text
    assert "ffmpeg" not in text
    assert is_windows_mount(Path("/mnt/c/x"))
    assert not is_windows_mount(Path("/mnt/wsl/x"))
    assert not is_windows_mount(tmp_path)


def test_how_to_install_ffmpeg(wsl, monkeypatch, tmp_path):
    s = Settings(library_dir=tmp_path, data_dir=tmp_path)
    s.ffmpeg = None
    assert "sudo apt install ffmpeg" in s.warnings()[0]
    monkeypatch.setattr(paths, "WINDOWS", True)
    assert "winget install Gyan.FFmpeg" in s.warnings()[0]


def test_list_folder(tmp_path):
    from phobos.paths import list_folder

    for d in ["Beta", "alpha", ".hidden", "$RECYCLE.BIN", "System Volume Information"]:
        (tmp_path / d).mkdir()
    for f in ["a.jpg", "b.MOV", "notes.txt"]:
        (tmp_path / f).write_bytes(b"x")
    listing = list_folder(tmp_path)
    assert [d["name"] for d in listing["dirs"]] == ["alpha", "Beta"]
    assert listing["dirs"][0]["path"] == str(tmp_path / "alpha")
    assert listing["media_files"] == 2
    assert listing["parent"] == str(tmp_path.parent)
    assert listing["truncated"] is False
    assert list_folder(Path("/"))["parent"] is None


def test_browse_roots(wsl, tmp_path, monkeypatch):
    from phobos.paths import browse_roots

    for rel in ["c/Users/me/Pictures", "c/Users/me/OneDrive/Imágenes", "c/Users/Public/Pictures",
                "c/Users/Default/Pictures", "d/Photos", "wsl/x", "wslg/y"]:  # fmt: skip
        (tmp_path / rel).mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: Path("/home/me"))
    # A locked profile (e.g. the Guest account) must not hide everyone else's folders.
    locked = tmp_path / "c/Users/Guest"
    locked.mkdir()
    locked.chmod(0)
    try:
        roots = browse_roots(tmp_path)
    finally:
        locked.chmod(0o755)
    assert roots == [
        {"label": "Pictures", "path": str(tmp_path / "c/Users/me/Pictures")},
        {"label": "Imágenes (OneDrive)", "path": str(tmp_path / "c/Users/me/OneDrive/Imágenes")},
        {"label": "C:", "path": str(tmp_path / "c")},
        {"label": "D:", "path": str(tmp_path / "d")},
        {"label": "Linux home", "path": str(Path("/home/me"))},
    ]
    assert browse_roots(tmp_path / "missing") == [
        {"label": "Linux home", "path": str(Path("/home/me"))}
    ]


@pytest.mark.skipif(os.name == "nt" or os.geteuid() == 0, reason="needs folders it can't read")
def test_browse_roots_leaves_out_folders_it_cannot_open(wsl, tmp_path, monkeypatch):
    """Another user's Pictures can be seen but not opened: the picker would start on an error."""
    from phobos.paths import browse_roots

    for rel in ["c/Users/Guest/Pictures", "c/Users/me/Pictures", "e"]:
        (tmp_path / rel).mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: Path("/home/me"))
    closed = [tmp_path / rel for rel in ("c/Users/Guest/Pictures", "c/Users/Guest", "e")]
    for folder in closed:
        folder.chmod(0o111)
    try:
        roots = browse_roots(tmp_path)
    finally:
        for folder in reversed(closed):
            folder.chmod(0o755)
    assert [r["label"] for r in roots] == ["Pictures", "C:", "Linux home"]
    assert roots[0]["path"] == str(tmp_path / "c/Users/me/Pictures")


def test_browse_roots_on_windows(windows, tmp_path, monkeypatch):
    from phobos.paths import browse_roots

    home, card = tmp_path / "me", tmp_path / "E"
    for folder in (home / "Pictures", home / "OneDrive" / "Imágenes", card):
        folder.mkdir(parents=True)
    monkeypatch.setattr(Path, "home", lambda: home)
    drives = [str(card), str(tmp_path / "empty card reader")]
    monkeypatch.setattr(paths, "_windows_drives", lambda: drives)
    assert browse_roots() == [
        {"label": "Pictures", "path": str(home / "Pictures")},
        {"label": "Imágenes (OneDrive)", "path": str(home / "OneDrive" / "Imágenes")},
        {"label": str(card)[:2], "path": str(card)},
        {"label": "Your user folder", "path": str(home)},
    ]
