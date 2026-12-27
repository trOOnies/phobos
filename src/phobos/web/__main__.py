"""``python -m phobos.web`` / ``phobos-web``: run the web app."""

from __future__ import annotations

import argparse
import json
import logging
import os
import socket
import sys
import threading
import time
import urllib.request
import webbrowser
from collections.abc import Callable
from http.client import HTTPException
from pathlib import Path

import uvicorn

from phobos.config import Settings, load_settings
from phobos.web.app import RELOAD_ENV, create_app
from phobos.web.security import ALLOWED_HOSTS_ENV, HOST_ENV, WILDCARD_BINDS

APP_DIR = Path(__file__).resolve().parents[3]
WAIT_FOR_SERVER_S = 60  # how long --open waits for the server before giving up


def local_host(host: str) -> str:
    """The host to reach Phobos at from this computer: itself when bound to every address."""
    host = host.strip("[]")
    return "127.0.0.1" if host in ("", "0.0.0.0", "::") else host


def browser_url(host: str, port: int) -> str:
    """The address to open Phobos at in a browser."""
    host = local_host(host)
    return f"http://{f'[{host}]' if ':' in host else host}:{port}"


def answers(host: str, port: int) -> bool:
    """Whether a program answers at this host and port."""
    try:
        with socket.create_connection((local_host(host), port), timeout=1):
            return True
    except OSError:
        return False


def port_owner(host: str, port: int) -> str | None:
    """Who answers at this host and port: ``None`` if nobody (the port is free),
    ``"phobos"`` if a Phobos (its API is titled so), else ``"other"``."""
    if not answers(host, port):
        return None
    try:
        with urllib.request.urlopen(f"{browser_url(host, port)}/openapi.json", timeout=5) as res:
            title = json.load(res).get("info", {}).get("title")
    except (OSError, ValueError, AttributeError, HTTPException):  # not a web server, or not ours
        return "other"
    return "phobos" if title == "Phobos" else "other"


def open_when_up(
    url: str, is_up: Callable[[], bool], timeout: float = WAIT_FOR_SERVER_S
) -> threading.Thread:
    """Open ``url`` in the default browser once the server is up, from a thread: the server
    runs meanwhile."""

    def wait_and_open() -> None:
        deadline = time.monotonic() + timeout
        while time.monotonic() < deadline:
            if is_up():
                webbrowser.open(url)
                return
            time.sleep(0.2)

    thread = threading.Thread(target=wait_and_open, name="open-browser", daemon=True)
    thread.start()
    return thread


def serve(settings: Settings) -> None:
    """Run Phobos until Exit or Ctrl+C. Exit asks the server itself to stop: on Windows a
    signal would end the process on the spot, running imports included."""
    app = create_app(settings)
    server = uvicorn.Server(uvicorn.Config(app, host=settings.host, port=settings.port))

    def stop() -> None:
        server.should_exit = True

    app.state.stop_server = stop
    try:
        server.run()
    except KeyboardInterrupt:  # Ctrl+C, after uvicorn has closed everything
        return
    if not server.started:
        sys.exit(3)  # as uvicorn.run does, e.g. when the port is taken


def main(argv: list[str] | None = None) -> None:
    parser = argparse.ArgumentParser(prog="phobos-web", description=__doc__)
    parser.add_argument("--config", help="path to a YAML config file")
    parser.add_argument("--host", help="bind address (default 127.0.0.1)")
    parser.add_argument("--port", type=int, help="port (default 8005)")
    parser.add_argument("--reload", action="store_true", help="auto-reload on code changes")
    parser.add_argument("--open", action="store_true", help="open Phobos in the browser")
    args = parser.parse_args(argv)

    settings = load_settings(args.config, host=args.host, port=args.port)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s:     %(name)s: %(message)s")

    url = browser_url(settings.host, settings.port)
    owner = port_owner(settings.host, settings.port)
    if owner == "phobos":
        print(f"Phobos is already running at {url}")
        if args.open:
            webbrowser.open(url)
        return
    if owner == "other":
        raise SystemExit(
            f"Phobos did not start: another program is using port {settings.port}.\n"
            f"Start Phobos on another one, e.g. with --port {settings.port + 100}."
        )

    if settings.library_dir == APP_DIR:
        raise SystemExit(
            f"Phobos did not start: {APP_DIR} is the folder of the app itself, and would also be\n"
            "the one of your photos (for Windows, Phobos and phobos are the same name). Get the\n"
            "app in a folder with another name, like phobos-app, or set library_dir in the config."
        )

    allowed = settings.allowed_hosts or os.environ.get(ALLOWED_HOSTS_ENV)
    if settings.host in WILDCARD_BINDS and not allowed:
        print(
            "Note: other devices can reach this address, but Phobos only answers to this\n"
            "computer's own names. To open it from them, list the names or addresses you'll use\n"
            f"in {ALLOWED_HOSTS_ENV}, separated by commas, or in allowed_hosts in the config."
        )
    if args.open:
        open_when_up(url, lambda: answers(settings.host, settings.port))
    print(f"Phobos runs at {url} while this window is open (library: {settings.library_dir}).")
    print("The door, at the top right of the app, stops it.", flush=True)

    if not args.reload:
        serve(settings)
        return
    if args.config:
        # The factory re-reads settings in the reloaded worker process.
        os.environ["PHOBOS_CONFIG"] = args.config
    os.environ[HOST_ENV] = settings.host  # a name the app answers to
    # Tells the worker that Exit must stop the reloader process too (see app.stop_server).
    os.environ[RELOAD_ENV] = "1"
    uvicorn.run(
        "phobos.web.app:create_app",
        factory=True,
        host=settings.host,
        port=settings.port,
        reload=True,
        reload_dirs=[str(Path(__file__).parent.parent)],
    )


if __name__ == "__main__":
    main()
