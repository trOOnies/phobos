"""Keeping other web sites out.

The app has no login: it trusts whoever can reach it, which should only be you, on this
computer. A page from anywhere else can still make your browser send requests here, so:

- the ``Host`` header must name this computer, or a name you allowed: DNS rebinding points a
  site's own domain at 127.0.0.1 to read and change your data, and that domain is the host its
  requests carry;
- requests that another site starts (a form, an image, a script's) are refused. Following a
  plain link here still works;
- no page can show the app in a frame, to have you click on it without knowing.

This file is the same in implicated, pamela, persephone, phobos, plasma, pledger and ptili, but
for the three names below. Change it in all of them.
"""

from __future__ import annotations

import os
from collections.abc import Callable, Iterable, Mapping
from urllib.parse import urlsplit

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, PlainTextResponse, Response

APP = "Phobos"
# Set to the --host the app is started with, which it answers to as well (the worker of the
# reloader inherits it).
HOST_ENV = "PHOBOS_HOST"
# More names to answer to, separated by commas ("*" for any, which turns the check off).
ALLOWED_HOSTS_ENV = "PHOBOS_ALLOWED_HOSTS"

LOCAL_HOSTS = ("localhost", "127.0.0.1", "::1")  # names that only ever mean this computer
WILDCARD_BINDS = ("", "0.0.0.0", "::")  # "every address" when bound to: not names to allow
SAFE_METHODS = ("GET", "HEAD", "OPTIONS")


def allowed_hosts(bound: str | None = None, more: Iterable[str] = ()) -> frozenset[str]:
    """The names the app answers to: this computer's, the address it is ``bound`` to (by default
    its --host) and those you allowed, in the environment or in ``more``."""
    if bound is None:
        bound = os.environ.get(HOST_ENV, "")
    hosts = [*LOCAL_HOSTS, *os.environ.get(ALLOWED_HOSTS_ENV, "").split(","), *more]
    if bound not in WILDCARD_BINDS:
        hosts.append(bound)
    return frozenset(name for host in hosts if (name := host.strip().strip("[]").lower()))


def host_allowed(host_header: str, allowed: Iterable[str]) -> bool:
    """Whether a ``Host`` header, with or without a port, names an allowed host."""
    try:
        name = urlsplit(f"//{host_header}").hostname
    except ValueError:  # e.g. an IPv6 address cut short
        return False
    return "*" in allowed or name in allowed


def from_another_site(method: str, headers: Mapping[str, str]) -> bool:
    """Whether another site started this request. Other ports of this computer count as one.

    Browsers say so in the ``Sec-Fetch-*`` headers, or at least in ``Origin`` or ``Referer`` when
    they don't send those (old ones, or at an address that is not this computer's). Scripts and
    curl send none of them, and are let through."""
    site = headers.get("sec-fetch-site")
    if site is not None:
        return site not in ("same-origin", "none") and not (
            method in SAFE_METHODS
            and headers.get("sec-fetch-mode") == "navigate"
            and headers.get("sec-fetch-dest") == "document"
        )
    source = headers.get("origin") or headers.get("referer")
    if not source or method in SAFE_METHODS:
        return False
    try:
        return urlsplit(source).netloc.lower() != headers.get("host", "").lower()
    except ValueError:
        return True


def _refuse(request: Request, status_code: int, message: str) -> Response:
    if request.url.path.startswith("/api/"):
        return JSONResponse({"detail": message}, status_code)
    return PlainTextResponse(message, status_code)


def keep_other_sites_out(app: FastAPI, allowed: Iterable[str] | None = None) -> None:
    """Refuse those requests, answering only to the ``allowed`` hosts (by default, those of
    ``allowed_hosts``). Add it after the middleware that does any work, so that it runs first."""
    allowed = allowed_hosts() if allowed is None else frozenset(allowed)

    @app.middleware("http")
    async def guard(request: Request, call_next: Callable) -> Response:
        if not host_allowed(request.headers.get("host", ""), allowed):
            response = _refuse(
                request,
                400,
                f"{APP} only answers to this computer's own names (like localhost). "
                f"To reach it by another name, add it to {ALLOWED_HOSTS_ENV}.",
            )
        elif from_another_site(request.method, request.headers):
            response = _refuse(
                request, 403, f"{APP} doesn't take requests started by other web sites."
            )
        else:
            response = await call_next(request)
        response.headers.setdefault("X-Frame-Options", "DENY")
        return response
