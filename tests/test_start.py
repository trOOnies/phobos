"""Starting Phobos and stopping it: the door, the port, the browser, content types."""

import json
import socket
import threading
import time
import urllib.request
from collections.abc import Callable, Iterator
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import pytest

from phobos.config import Settings
from phobos.web import __main__ as web
from phobos.web import app as web_app


@pytest.fixture
def new_folder(tmp_path, monkeypatch) -> Path:
    """An empty folder for Phobos' library and data, with nothing on its port."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.setenv("PHOBOS_LIBRARY_DIR", str(tmp_path / "library"))
    monkeypatch.setenv("PHOBOS_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr("phobos.config.DEFAULT_CONFIG_PATH", tmp_path / "none.yaml")
    for name in (web.RELOAD_ENV, web.HOST_ENV, web.ALLOWED_HOSTS_ENV):
        monkeypatch.setenv(name, "")  # undone after the test
    monkeypatch.setattr(web, "port_owner", lambda host, port: None)
    return tmp_path


def free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


class FakeServer:
    """uvicorn.Server, but run() only records it ran (and may fail like the real one)."""

    def __init__(self, config, fail: BaseException | None = None, starts: bool = True):
        self.config, self.fail, self.starts = config, fail, starts
        self.should_exit = self.started = False

    def run(self) -> None:
        if self.fail:
            raise self.fail
        self.started = self.starts


def settings_for(port: int) -> Settings:
    return web.load_settings(None, port=port)


def run_serve(monkeypatch, **kwargs) -> FakeServer:
    servers = []

    def make(config) -> FakeServer:
        servers.append(FakeServer(config, **kwargs))
        return servers[0]

    monkeypatch.setattr(web.uvicorn, "Server", make)
    web.serve(settings_for(8123))
    return servers[0]


def test_ctrl_c_and_a_failed_start(new_folder, monkeypatch):
    run_serve(monkeypatch, fail=KeyboardInterrupt())  # returns: uvicorn closed everything
    with pytest.raises(SystemExit) as error:
        run_serve(monkeypatch, starts=False)  # e.g. the port was taken meanwhile
    assert error.value.code == 3


def test_exit_button_asks_the_server_to_stop(new_folder, monkeypatch):
    fake = run_serve(monkeypatch)
    assert (fake.config.host, fake.config.port) == ("127.0.0.1", 8123)
    assert not fake.should_exit
    fake.config.app.state.stop_server()
    assert fake.should_exit


def test_exit_button_stops_a_real_server_without_a_signal(new_folder, monkeypatch):
    """The whole way, as on Windows: the page gets its answer, then it stops."""
    monkeypatch.setattr(web_app, "stop_server", lambda: pytest.fail("signalled"))
    port = free_port()
    pages = []

    def press_exit() -> None:
        deadline = time.monotonic() + 10
        while not web.answers("127.0.0.1", port) and time.monotonic() < deadline:
            time.sleep(0.05)
        request = urllib.request.Request(
            f"http://127.0.0.1:{port}/api/shutdown", method="POST", headers={"X-Phobos": "1"}
        )
        with urllib.request.urlopen(request, timeout=10) as response:
            pages.append(response.read().decode())

    presser = threading.Thread(target=press_exit, daemon=True)
    presser.start()
    web.serve(settings_for(port))  # returns once the button has stopped it
    presser.join(timeout=10)
    assert json.loads(pages[0]) == {"stopping": True}


def test_reload_runs_under_the_reloader(new_folder, monkeypatch):
    runs = []
    monkeypatch.setattr(web.uvicorn, "run", lambda app, **k: runs.append((app, k["reload"])))
    monkeypatch.setattr(web, "serve", lambda settings: pytest.fail("without the reloader"))
    web.main(["--reload"])
    assert runs == [("phobos.web.app:create_app", True)]


@pytest.mark.parametrize(("host", "noted"), [("0.0.0.0", True), ("192.168.1.20", False)])
def test_beyond_this_computer(new_folder, monkeypatch, capsys, host, noted):
    served = []
    monkeypatch.setattr(web, "serve", served.append)
    # The worker of the reloader reads the settings again.
    monkeypatch.setattr(web.uvicorn, "run", lambda app, **k: served.append(web.load_settings(None)))
    for flags in ([], ["--reload"]):
        web.main(["--host", host, *flags])
        assert ("PHOBOS_ALLOWED_HOSTS" in capsys.readouterr().out) == noted
        assert (host in served[-1].host_names()) != noted


def test_allowed_hosts_from_the_environment(new_folder, monkeypatch, capsys):
    monkeypatch.setattr(web, "serve", lambda settings: None)
    monkeypatch.setenv("PHOBOS_ALLOWED_HOSTS", " Phobos.lan, 192.168.1.5,")
    web.main(["--host", "0.0.0.0"])
    assert "PHOBOS_ALLOWED_HOSTS" not in capsys.readouterr().out
    names = web.load_settings(None).host_names()
    assert names == ["localhost", "127.0.0.1", "::1", "phobos.lan", "192.168.1.5"]


@pytest.fixture
def running() -> Iterator[Callable[[str | None], int]]:
    """Start a web server whose API has this title (or a page if None): its port."""
    servers = []

    def start(title: str | None) -> int:
        is_api = title is not None
        body = json.dumps({"info": {"title": title}}).encode() if is_api else b"<p>Not an API"

        class Handler(BaseHTTPRequestHandler):
            def do_GET(self) -> None:
                self.send_response(200)
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args) -> None:
                pass

        httpd = HTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=httpd.serve_forever, daemon=True).start()
        servers.append(httpd)
        return httpd.server_address[1]

    yield start
    for httpd in servers:
        httpd.shutdown()
        httpd.server_close()


def test_who_has_the_port(running):
    assert web.port_owner("127.0.0.1", free_port()) is None
    assert web.port_owner("127.0.0.1", running("Phobos")) == "phobos"
    assert web.port_owner("0.0.0.0", running("Phobos")) == "phobos"  # this computer
    assert web.port_owner("127.0.0.1", running("another app")) == "other"
    assert web.port_owner("127.0.0.1", running(None)) == "other"


def test_a_program_that_is_not_a_web_server_has_the_port():
    with socket.create_server(("127.0.0.1", 0)) as listener:

        def greet() -> None:
            for _ in range(2):  # the first connection only checks that somebody answers
                connection, _address = listener.accept()
                with connection:
                    connection.sendall(b"220 mail.example ready\r\n")

        greeter = threading.Thread(target=greet, daemon=True)
        greeter.start()
        assert web.port_owner("127.0.0.1", listener.getsockname()[1]) == "other"
        greeter.join(timeout=5)


def test_the_api_title_is_the_one_looked_for(client):
    assert client.get("/openapi.json").json()["info"]["title"] == "Phobos"


@pytest.mark.parametrize("flags", [[], ["--open"]])
def test_already_running(new_folder, monkeypatch, capsys, flags):
    opened = []
    monkeypatch.setattr(web, "port_owner", lambda host, port: "phobos")
    monkeypatch.setattr(web, "serve", lambda settings: pytest.fail("started twice"))
    monkeypatch.setattr(web.webbrowser, "open", opened.append)
    web.main(["--port", "8002", *flags])
    assert "already running at http://127.0.0.1:8002" in capsys.readouterr().out
    assert opened == (["http://127.0.0.1:8002"] if flags else [])
    assert list(new_folder.iterdir()) == []  # a second start creates nothing


def test_another_program_on_the_port(new_folder, monkeypatch):
    monkeypatch.setattr(web, "port_owner", lambda host, port: "other")
    monkeypatch.setattr(web, "serve", lambda settings: pytest.fail("started"))
    with pytest.raises(SystemExit, match="--port 8006"):
        web.main([])


def test_open_waits_for_the_server(new_folder, monkeypatch):
    order = []
    monkeypatch.setattr(web, "open_when_up", lambda url, is_up: order.append(("open", url)))
    monkeypatch.setattr(web, "serve", lambda settings: order.append(("serve", settings.port)))
    web.main(["--open", "--port", "8002"])
    assert order == [("open", "http://127.0.0.1:8002"), ("serve", 8002)]
    order.clear()
    web.main([])
    assert order == [("serve", 8005)]


def test_opens_the_browser_once_up(monkeypatch):
    opened, up = [], iter([False, False, True])
    monkeypatch.setattr(web.webbrowser, "open", opened.append)
    web.open_when_up("http://127.0.0.1:8000", lambda: next(up)).join(timeout=5)
    assert opened == ["http://127.0.0.1:8000"]
    web.open_when_up("http://127.0.0.1:8000", lambda: False, timeout=0.3).join(timeout=5)
    assert len(opened) == 1  # gave up


@pytest.mark.parametrize(
    "host, url",
    [
        ("127.0.0.1", "http://127.0.0.1:80"),
        ("0.0.0.0", "http://127.0.0.1:80"),
        ("::", "http://127.0.0.1:80"),
        ("[::1]", "http://[::1]:80"),
        ("localhost", "http://localhost:80"),
    ],
)
def test_browser_url(host, url):
    assert web.browser_url(host, 80) == url


@pytest.mark.parametrize(
    "name, content_type",
    [
        ("js/main.js", "text/javascript"),
        ("css/app.css", "text/css"),
        ("favicon.svg", "image/svg+xml"),
    ],
)
def test_static_files_have_their_content_type(client, name, content_type):
    assert client.get(f"/static/{name}").headers["content-type"].startswith(content_type)


def test_the_library_cannot_be_the_folder_of_the_app(new_folder, monkeypatch):
    """~/Phobos and a clone in ~/phobos are the same folder on Windows."""
    monkeypatch.setenv("PHOBOS_LIBRARY_DIR", str(web.APP_DIR))
    monkeypatch.setattr(web, "serve", lambda settings: pytest.fail("started"))
    assert (web.APP_DIR / "pyproject.toml").is_file()
    with pytest.raises(SystemExit, match="phobos-app"):
        web.main([])
