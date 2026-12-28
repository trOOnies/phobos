"""FastAPI application factory."""

from __future__ import annotations

import logging
import mimetypes
import os
import signal
import sqlite3
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from datetime import date
from pathlib import Path

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates
from starlette.middleware.trustedhost import TrustedHostMiddleware

from phobos import __version__, db, repo
from phobos.config import Settings, load_settings
from phobos.jobs import JobManager
from phobos.library import Library
from phobos.web.api import router

log = logging.getLogger(__name__)

HERE = Path(__file__).parent
CSRF_HEADER = "x-phobos"
SAFE_METHODS = {"GET", "HEAD", "OPTIONS"}


class DevStaticFiles(StaticFiles):
    """Static files that the browser always revalidates (cheap 304s on localhost),
    so edits to the JS/CSS show up on reload without cache-busting machinery."""

    def file_response(self, *args, **kwargs):
        response = super().file_response(*args, **kwargs)
        response.headers["Cache-Control"] = "no-cache"
        return response


RELOAD_ENV = "PHOBOS_RELOAD"

# Windows takes these from its registry, where some are missing and other programs may have
# changed the rest. Browsers refuse scripts and styles that come as plain text.
for suffix, media_type in {
    ".js": "text/javascript",
    ".css": "text/css",
    ".svg": "image/svg+xml",
}.items():
    mimetypes.add_type(media_type, suffix)


def stop_server() -> None:
    """Ask uvicorn to shut down gracefully, as if Ctrl+C was pressed in its terminal.

    With ``--reload`` the app runs in a worker process under a reloader that would
    just keep waiting for file changes, so the reloader is stopped instead (it then
    stops the worker). Without it, ``phobos.web.__main__`` sets ``app.state.stop_server``
    to ask the server itself: on Windows a signal ends the process on the spot.
    """
    target = os.getppid() if os.environ.get(RELOAD_ENV) == "1" else os.getpid()
    os.kill(target, signal.SIGTERM)


def from_another_site(request: Request) -> bool:
    """Whether the browser says that another site started this request, other than by a link."""
    headers = request.headers
    return headers.get("sec-fetch-site") not in (None, "same-origin", "none") and not (
        request.method in SAFE_METHODS
        and headers.get("sec-fetch-mode") == "navigate"
        and headers.get("sec-fetch-dest") == "document"
    )


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or load_settings()

    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        library = Library(settings)
        app.state.library = library
        if leftovers := library.clear_zip_scratch():
            log.info("deleted %d leftover file(s) from unpacking zips", leftovers)
        app.state.jobs = JobManager(library)
        app.state.jobs.fill_places()
        with library.conn() as conn:
            if stale := repo.interrupt_unfinished_imports(conn):
                log.info("marked %d unfinished import(s) from a previous run as interrupted", stale)
        for warning in settings.warnings():
            log.warning(warning)
        log.info("library: %s | data: %s", settings.library_dir, settings.data_dir)
        yield
        app.state.jobs.shutdown()
        library.close()
        # Only the database: the photos and videos are plain files of their own.
        try:
            db.daily_backup(settings.db_path, settings.backups_dir, date.today())
        except (OSError, sqlite3.Error):
            log.exception("Phobos couldn't write today's backup")

    app = FastAPI(title="Phobos", version=__version__, lifespan=lifespan)
    app.state.stop_server = stop_server  # swapped out by __main__ and in tests

    # The server only listens on localhost, but any web page open in the browser
    # can still send requests to it. Four cheap defences:
    #  * Host allowlist - blocks DNS-rebinding attacks.
    #  * A custom header on state-changing API calls - browsers won't send custom
    #    headers cross-origin without a CORS preflight, which we never approve.
    #  * Nothing another site asks for, like your photos in an <img>, except following a
    #    link here. Browsers say who asks in Sec-Fetch-*, at this computer's own names.
    #  * No frames - so another site can't trick you into clicking in Phobos' own pages.
    #    (A Host header has its IPv6 addresses in brackets.)
    hosts = [f"[{name}]" if ":" in name else name for name in settings.host_names()]
    app.add_middleware(TrustedHostMiddleware, allowed_hosts=hosts)

    @app.middleware("http")
    async def require_csrf_header(request: Request, call_next):
        if (
            request.method not in SAFE_METHODS
            and request.url.path.startswith("/api/")
            and request.headers.get(CSRF_HEADER) != "1"
        ):
            return JSONResponse({"detail": "missing X-Phobos header"}, status_code=403)
        return await call_next(request)

    @app.middleware("http")
    async def refuse_other_sites(request: Request, call_next):
        if from_another_site(request):
            return JSONResponse({"detail": "other sites can't use Phobos"}, status_code=403)
        return await call_next(request)

    # Added last, so it runs first: every response has them, refusals too.
    @app.middleware("http")
    async def refuse_frames(request: Request, call_next):
        response = await call_next(request)
        response.headers["X-Frame-Options"] = "DENY"
        response.headers["Content-Security-Policy"] = "frame-ancestors 'none'"
        return response

    app.include_router(router)
    app.mount("/static", DevStaticFiles(directory=HERE / "static"), name="static")
    templates = Jinja2Templates(directory=HERE / "templates")

    @app.get("/", response_class=HTMLResponse, include_in_schema=False)
    def index(request: Request):
        return templates.TemplateResponse(request, "index.html", {"version": __version__})

    return app
