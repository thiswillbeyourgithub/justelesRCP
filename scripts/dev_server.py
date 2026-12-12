# /// script
# requires-python = ">=3.11"
# dependencies = ["click", "loguru", "brotli>=1.1"]
# ///
"""Serve the built `dist/` locally, the way the production Caddy does.

`python -m http.server` is not enough for this site, for three reasons:

* The drug pages under `/rcp/` and `/eu/` are stored brotli-only (`<slug>.html.br`,
  no plain sibling) and linked without the `.html`, so a plain file server 404s on
  every one of them. Caddy's `@br_only` route serves them with `Content-Encoding: br`;
  here they are decompressed on the fly, because a browser on plain `http://` does
  not always advertise brotli.
* `/api/*` goes to the refresh service and `/api/sem/*` to the embed service. They
  are proxied here to locally running copies (502 when absent, which is also what
  Caddy answers, so the "indisponible" paths get exercised too).
* **The response headers, the Content-Security-Policy first, are read out of
  `docker/Caddyfile`** rather than restated, including the `?debug=1` relaxation
  (`header @debug { CSP "find" "replace" }`). A local server without the CSP hides a
  whole class of production-only breakage, e.g. a `style=""` attribute that works
  here and is silently blocked once deployed.

Deliberate differences: no rate limiting, no Markdown twins for AI agents (`/md/*`
needs the refresh service: start it and the `/api/` proxy covers `/api/md/*`), and
`/app-config.js` is the local fallback that build.py copies into `dist/` (empty
analytics, no DEV banner).

Run the upstreams, if wanted, in other terminals:

    uv run src/refresh-service.py --port 8460
    uv run src/embed-service.py --port 8461 --no-backlog

Usage: uv run scripts/dev_server.py [--port 8449] [--root dist]

Adapted by Claude Code from justelesdocs/scripts/dev_server.py.
"""

from __future__ import annotations

import functools
import http.server
import json
import re
import socketserver
import urllib.error
import urllib.request
from pathlib import Path

import brotli
import click
from loguru import logger

REPO = Path(__file__).resolve().parent.parent

HEADER_BLOCK = re.compile(r"^\theader\s*\{\n(.*?)^\t\}", re.M | re.S)
DEBUG_BLOCK = re.compile(r"^\theader\s+@debug\s*\{\n(.*?)^\t\}", re.M | re.S)
HEADER_LINE = re.compile(r'^\s*([A-Za-z-]+)\s+"([^"]*)"\s*$', re.M)
REPLACE_LINE = re.compile(r'^\s*([A-Za-z-]+)\s+"([^"]*)"\s+"([^"]*)"\s*$', re.M)
HIDE = re.compile(r"^\s*hide\s+(.+)$", re.M)
PLACEHOLDER = re.compile(r"\{\$[A-Z_]+:([^}]*)\}")
# Paths Caddy routes to the brotli-only page store (Caddyfile `@br_only`).
BR_ONLY = re.compile(r"^/(rcp|eu)/(?!img/)")


def strip_comments(text: str) -> str:
    """Drop Caddyfile `#` comment lines, so a directive named in a comment is ignored."""
    return re.sub(r"(?m)^\s*#.*$", "", text)


def _resolve(value: str) -> str:
    """`{$VAR:default}` -> default, whitespace collapsed (locally no analytics origin)."""
    return re.sub(r"\s+", " ", PLACEHOLDER.sub(r"\1", value)).strip()


def read_caddy(caddyfile: Path) -> tuple[dict[str, str], list[tuple[str, str, str]], set[str]]:
    """Read what this server mimics out of the Caddyfile.

    Returns
    -------
    headers
        The site-wide `header { ... }` block, e.g. ``{"Content-Security-Policy": "default-src 'self'; ..."}``.
        Removals (``-Server``) are skipped.
    debug_replacements
        ``[(name, find, replace), ...]`` from ``header @debug { ... }``, applied when
        the query string has ``debug=1``.
    hidden
        Basenames `file_server` refuses to serve (`hide`).
    """
    try:
        text = strip_comments(caddyfile.read_text(encoding="utf-8"))
    except OSError as exc:
        raise click.ClickException(f"cannot read {caddyfile}: {exc}") from exc
    block = HEADER_BLOCK.search(text)
    headers = {n: _resolve(v) for n, v in HEADER_LINE.findall(block.group(1))} if block else {}
    debug = DEBUG_BLOCK.search(text)
    replacements = REPLACE_LINE.findall(debug.group(1)) if debug else []
    hidden = {name for line in HIDE.findall(text) for name in line.split()}
    return headers, replacements, hidden


def headers_for(path_and_query: str, headers: dict[str, str],
                replacements: list[tuple[str, str, str]]) -> dict[str, str]:
    """The headers for one request: the site-wide set, relaxed for ``?debug=1``."""
    out = dict(headers)
    query = path_and_query.split("?", 1)[1] if "?" in path_and_query else ""
    if "debug=1" in query.split("&"):
        for name, find, replace in replacements:
            if name in out:
                out[name] = out[name].replace(find, replace)
    return out


class Handler(http.server.SimpleHTTPRequestHandler):
    """Static files from `dist/` with Caddy's lookups, plus the two API proxies."""

    refresh_upstream = "http://127.0.0.1:8460"
    embed_upstream = "http://127.0.0.1:8461"
    headers_site: dict[str, str] = {}
    debug_replacements: list[tuple[str, str, str]] = []
    hidden: set[str] = set()
    timeout = 30.0

    def _upstream(self) -> str | None:
        path = self.path.split("?", 1)[0]
        if path.startswith("/api/sem/"):
            return self.embed_upstream
        if path.startswith("/api/"):
            return self.refresh_upstream
        return None

    def do_POST(self) -> None:  # noqa: N802 (http.server's naming)
        base = self._upstream()
        if base is None:
            self.send_error(404)
            return
        body = self.rfile.read(int(self.headers.get("Content-Length") or 0))
        self._forward(urllib.request.Request(
            f"{base}{self.path}", data=body, method="POST",
            headers={"Content-Type": self.headers.get("Content-Type", "application/json")}))

    def do_GET(self) -> None:  # noqa: N802
        base = self._upstream()
        if base is not None:
            self._forward(urllib.request.Request(f"{base}{self.path}", method="GET"))
            return
        path = urllib.request.unquote(self.path.split("?", 1)[0])
        if path.rsplit("/", 1)[-1] in self.hidden:
            self.send_error(404)
            return
        root = Path(self.directory)
        rel = path.lstrip("/")
        if BR_ONLY.match(path):
            for candidate in (f"{rel}.br", f"{rel}.html.br"):
                target = root / candidate
                if not (root / rel).is_file() and target.is_file():
                    ctype = "application/json" if rel.endswith(".vec.json") else "text/html; charset=utf-8"
                    self._send(200, ctype, brotli.decompress(target.read_bytes()))
                    return
        # try_files {path} {path}.html {path}/index.html
        if not (root / rel).exists() and (root / f"{rel}.html").is_file():
            self.path = path + ".html"
        super().do_GET()

    def _send(self, status: int, ctype: str, payload: bytes) -> None:
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(payload)))
        self.end_headers()
        self.wfile.write(payload)

    def _forward(self, request: urllib.request.Request) -> None:
        """Pass one request upstream; a service that is down answers 502, like Caddy."""
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as answer:
                payload, status = answer.read(), answer.status
                ctype = answer.headers.get("Content-Type", "application/json")
        except urllib.error.HTTPError as exc:
            payload, status = exc.read(), exc.code
            ctype = exc.headers.get("Content-Type", "application/json")
        except OSError as exc:
            logger.error(f"upstream {request.full_url} unreachable: {exc}")
            payload, status, ctype = json.dumps({"error": "unavailable"}).encode(), 502, "application/json"
        self._send(status, ctype, payload)

    def end_headers(self) -> None:
        # Never cache locally: a rebuilt file must show on the next reload.
        self.send_header("Cache-Control", "no-store")
        for name, value in headers_for(self.path, self.headers_site, self.debug_replacements).items():
            self.send_header(name, value)
        super().end_headers()

    def log_message(self, fmt: str, *args) -> None:
        logger.debug(fmt % args)


class Server(socketserver.ThreadingTCPServer):
    """Threaded: a semantic search blocks on the embed service while the page keeps loading."""

    daemon_threads = True
    allow_reuse_address = True


@click.command()
@click.option("--root", type=click.Path(exists=True, file_okay=False, path_type=Path),
              default=REPO / "dist", show_default=True, help="Built site to serve.")
@click.option("--port", type=int, default=8449, show_default=True,
              help="Local port. Not 8459, so it cannot be confused with the container.")
@click.option("--host", default="127.0.0.1", show_default=True, help="Bind address.")
@click.option("--refresh-upstream", default="http://127.0.0.1:8460", show_default=True,
              help="refresh-service.py, for /api/*.")
@click.option("--embed-upstream", default="http://127.0.0.1:8461", show_default=True,
              help="embed-service.py, for /api/sem/*.")
@click.option("--caddyfile", type=click.Path(path_type=Path), default=REPO / "docker" / "Caddyfile",
              show_default=True, help="Where the headers and hidden files are read from.")
def main(root: Path, port: int, host: str, refresh_upstream: str, embed_upstream: str,
         caddyfile: Path) -> None:
    """Serve dist/ with the production headers and the API proxied to local services."""
    Handler.refresh_upstream = refresh_upstream.rstrip("/")
    Handler.embed_upstream = embed_upstream.rstrip("/")
    Handler.headers_site, Handler.debug_replacements, Handler.hidden = read_caddy(caddyfile)
    if "Content-Security-Policy" not in Handler.headers_site:
        logger.warning(f"no Content-Security-Policy found in {caddyfile}; serving without one.")
    if not (root / "index.html").is_file():
        logger.warning(f"{root} has no index.html: run `uv run src/build.py` first.")
    handler = functools.partial(Handler, directory=str(root.resolve()))
    with Server((host, port), handler) as server:
        logger.success(f"serving {root} on http://{host}:{port} "
                       f"(api -> {Handler.refresh_upstream}, api/sem -> {Handler.embed_upstream})")
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            logger.info("stopped")


if __name__ == "__main__":
    main()
