"""Local-only homeScout dashboard server (stdlib only).

    python dashboard/server.py [--port 8765] [--env-file .env]

Serves a listings board on http://127.0.0.1:<port>/. The server reads the Function App
listings URL and function key from the git-ignored .env, calls GET /api/listings itself
and returns server-rendered, HTML-escaped listing cards. The key never reaches the
browser, nothing is deployed, and the production Function App needs no CORS change.
"""
from __future__ import annotations

import argparse
import html
import http.client
import json
import logging
import math
import os
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from functools import partial
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

log = logging.getLogger("homescout.dashboard")

HOST = "127.0.0.1"
DEFAULT_PORT = 8765
URL_VAR = "HOMESCOUT_LISTINGS_URL"
KEY_VAR = "HOMESCOUT_FUNCTION_KEY"
DASHBOARD_DIR = Path(__file__).resolve().parent
REPO_ROOT = DASHBOARD_DIR.parent

STATIC_FILES = {
    "/": ("index.html", "text/html; charset=utf-8"),
    "/app.js": ("app.js", "text/javascript; charset=utf-8"),
    "/style.css": ("style.css", "text/css; charset=utf-8"),
}

SECURITY_HEADERS = {
    "Content-Security-Policy": (
        "default-src 'none'; script-src 'self'; style-src 'self'; connect-src 'self'; "
        "base-uri 'none'; form-action 'none'; frame-ancestors 'none'"
    ),
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "no-store",
}


class ConfigError(ValueError):
    """The dashboard cannot start because .env is incomplete or invalid."""


class ListingsAPIError(Exception):
    """A user-safe reason the listings could not be loaded (never contains the key or URL)."""


@dataclass(frozen=True)
class Config:
    listings_url: str
    function_key: str = ""


def _parse_env_value(raw: str) -> str:
    value = raw.strip()
    if len(value) >= 2 and value[0] in "'\"" and value[-1] == value[0]:
        return value[1:-1]
    for marker in (" #", "\t#"):
        value = value.split(marker, 1)[0]
    return "" if value.startswith("#") else value.strip()


def load_env_file(path: Path) -> dict[str, str]:
    """Parse KEY=VALUE lines; blank lines, comments, `export` and quotes are handled."""
    values: dict[str, str] = {}
    if not path.is_file():
        return values
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        name, raw = line.split("=", 1)
        values[name.strip().removeprefix("export ").strip()] = _parse_env_value(raw)
    return values


def load_config(env_file: Path, environ: Mapping[str, str]) -> Config:
    """Read the listings URL + function key; process environment overrides the .env file."""
    values = load_env_file(env_file)
    for name in (URL_VAR, KEY_VAR):
        if environ.get(name):
            values[name] = environ[name]
    url = values.get(URL_VAR, "").strip()
    if not url:
        raise ConfigError(f"{URL_VAR} is not set. Add it to {env_file} (see .env.example).")
    parts = urlsplit(url)
    if parts.scheme not in ("http", "https") or not parts.netloc:
        raise ConfigError(f"{URL_VAR} must be an http(s) URL ending in /api/listings.")
    return Config(listings_url=url, function_key=values.get(KEY_VAR, "").strip())


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    # Following a redirect would forward x-functions-key to another URL.
    def redirect_request(self, *args: Any, **kwargs: Any) -> None:
        return None


def fetch_listings(config: Config, timeout: float = 15.0) -> list[dict]:
    """GET the listings API with the function key in a header; map failures to safe text."""
    headers = {"Accept": "application/json"}
    if config.function_key:
        headers["x-functions-key"] = config.function_key
    request = urllib.request.Request(config.listings_url, headers=headers, method="GET")
    opener = urllib.request.build_opener(_NoRedirect)
    try:
        with opener.open(request, timeout=timeout) as response:
            body = response.read()
    except urllib.error.HTTPError as exc:
        status = exc.code
        exc.close()
        log.warning("listings API returned HTTP %s", status)
        if status in (HTTPStatus.UNAUTHORIZED, HTTPStatus.FORBIDDEN):
            raise ListingsAPIError(
                f"The listings API refused the request (HTTP {status}). "
                f"Check {KEY_VAR} in .env."
            ) from None
        raise ListingsAPIError(f"The listings API returned HTTP {status}.") from None
    except (urllib.error.URLError, http.client.HTTPException, OSError) as exc:
        log.warning("listings API unreachable: %s", type(exc).__name__)
        raise ListingsAPIError(
            f"Could not reach the listings API. Check {URL_VAR} and your connection."
        ) from None
    try:
        data = json.loads(body)
    except ValueError:
        raise ListingsAPIError("The listings API returned a response that is not JSON.") from None
    if not isinstance(data, list) or not all(isinstance(item, dict) for item in data):
        raise ListingsAPIError("The listings API returned an unexpected response shape.")
    return data


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
        return None
    return float(value)


def _text(value: Any) -> str:
    if isinstance(value, str):
        return value.strip()
    number = _number(value)
    return f"{number:g}" if number is not None else ""


def _grouped(number: float) -> str:
    return f"{number:,.0f}".replace(",", " ")


def _price(value: Any) -> str:
    number = _number(value)
    return f"{_grouped(number)} €" if number is not None else "—"


def _ppm2(value: Any) -> str:
    number = _number(value)
    return f"{_grouped(number)} €/m²" if number is not None else "—"


def _area(value: Any) -> str:
    number = _number(value)
    return f"{number:.1f}".removesuffix(".0") + " m²" if number is not None else "—"


def _score(value: Any) -> str:
    number = _number(value)
    return f"{number:.2f}" if number is not None else "—"


def _safe_url(value: Any) -> str | None:
    """Only absolute http(s) links: scraped URLs must never become javascript: links."""
    if not isinstance(value, str) or any(ord(ch) <= 0x20 or ord(ch) == 0x7F for ch in value):
        return None
    try:
        parts = urlsplit(value)
    except ValueError:
        return None
    return value if parts.scheme in ("http", "https") and parts.netloc else None


def _rank(item: dict) -> tuple[bool, float]:
    score = _number(item.get("score"))
    return (score is None, -(score or 0.0))


def _render_card(item: dict) -> str:
    rooms = _number(item.get("rooms"))
    title = _text(item.get("district")) or "Unknown district"
    if rooms is not None:
        title += f" · {rooms:g} rooms"
    fields = (
        ("Price", _price(item.get("price"))),
        ("Area", _area(item.get("area_m2"))),
        ("Price per m²", _ppm2(item.get("ppm2"))),
        ("Score", _score(item.get("score"))),
        ("Valuation", _text(item.get("valuation")) or "—"),
    )
    details = "".join(
        f"<div><dt>{label}</dt><dd>{html.escape(value)}</dd></div>" for label, value in fields
    )
    source = html.escape(_text(item.get("source")) or "source")
    url = _safe_url(item.get("url"))
    if url:
        link = (
            f'<a class="source" href="{html.escape(url)}" target="_blank" '
            f'rel="noopener noreferrer">Open on {source}</a>'
        )
    else:
        link = f'<p class="source no-link">No valid link from {source}</p>'
    return f'<li class="card"><h2>{html.escape(title)}</h2><dl>{details}</dl>{link}</li>'


def render_listings(listings: list[dict]) -> str:
    """HTML fragment for the board: ranked cards, or the empty-store message."""
    if not listings:
        return (
            '<p class="state">No listings stored yet. They appear here after the '
            "pipeline has run.</p>"
        )
    count = len(listings)
    noun = "listing" if count == 1 else "listings"
    cards = "\n".join(_render_card(item) for item in sorted(listings, key=_rank))
    return (
        f'<p class="summary">{count} {noun}, highest score first</p>\n'
        f'<ul class="cards">\n{cards}\n</ul>'
    )


def render_error(message: str) -> str:
    return (
        '<div class="state state-error" role="alert"><strong>Could not load listings.</strong> '
        f"{html.escape(message)}</div>"
    )


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "homeScoutDashboard"
    sys_version = ""

    def __init__(self, *args: Any, fetch: Callable[[], list[dict]], **kwargs: Any) -> None:
        self._fetch = fetch
        super().__init__(*args, **kwargs)

    def do_GET(self) -> None:
        if not self._host_allowed():
            self._send(HTTPStatus.FORBIDDEN, "text/plain; charset=utf-8", b"Forbidden host\n")
            return
        path = urlsplit(self.path).path
        if path == "/listings":
            try:
                status, body = HTTPStatus.OK, render_listings(self._fetch())
            except ListingsAPIError as exc:
                status, body = HTTPStatus.BAD_GATEWAY, render_error(str(exc))
            self._send(status, "text/html; charset=utf-8", body.encode("utf-8"))
            return
        asset = STATIC_FILES.get(path)
        if asset is None:
            self._send(HTTPStatus.NOT_FOUND, "text/plain; charset=utf-8", b"Not found\n")
            return
        name, content_type = asset
        self._send(HTTPStatus.OK, content_type, (DASHBOARD_DIR / name).read_bytes())

    def _host_allowed(self) -> bool:
        # Blocks DNS rebinding: a web page re-pointing its own hostname at 127.0.0.1
        # could otherwise read listings through this proxy.
        port = self.server.server_address[1]
        return self.headers.get("Host", "") in (f"{HOST}:{port}", f"localhost:{port}")

    def _send(self, status: HTTPStatus, content_type: str, body: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", content_type)
        self.send_header("Content-Length", str(len(body)))
        for name, value in SECURITY_HEADERS.items():
            self.send_header(name, value)
        self.end_headers()
        self.wfile.write(body)

    def log_message(self, format: str, *args: Any) -> None:
        log.info("%s %s", self.address_string(), format % args)


def make_server(config: Config, port: int = DEFAULT_PORT) -> ThreadingHTTPServer:
    """Build the dashboard server, bound to the loopback interface only."""
    handler = partial(DashboardHandler, fetch=partial(fetch_listings, config))
    return ThreadingHTTPServer((HOST, port), handler)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Local-only homeScout listings dashboard.")
    parser.add_argument("--port", type=int, default=DEFAULT_PORT, help="port on 127.0.0.1")
    parser.add_argument("--env-file", type=Path, default=REPO_ROOT / ".env",
                        help=f"file holding {URL_VAR} and {KEY_VAR}")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(levelname)s %(name)s: %(message)s")
    try:
        config = load_config(args.env_file, os.environ)
    except ConfigError as exc:
        log.error("%s", exc)
        return 2
    server = make_server(config, args.port)
    log.info("homeScout dashboard: http://%s:%d/ (Ctrl+C to stop)", HOST, server.server_address[1])
    try:
        server.serve_forever()
    except KeyboardInterrupt:
        log.info("stopping")
    finally:
        server.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
