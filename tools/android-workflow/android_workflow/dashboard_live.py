"""Serve a fresh HTML dashboard to the local browser on each reload."""
from __future__ import annotations

import json
import secrets
import webbrowser
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

from android_workflow import dashboard

SHELL_HEAD = """<!doctype html><html lang="en"><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>Android workflow dashboard</title>
<style>
:root { color-scheme: light dark; font: 14px/1.45 -apple-system, BlinkMacSystemFont, system-ui, sans-serif; }
body { margin: 0; color: CanvasText; background: Canvas; }
main { min-height: 100vh; display: grid; place-content: center; text-align: center; padding: 16px; box-sizing: border-box; }
iframe { position: fixed; inset: 0; border: 0; width: 100%; height: 100%; }
[role="status"]::before { content: ""; display: inline-block; vertical-align: -.2em; margin-right: .8em;
  width: 1em; height: 1em; border: 2px solid currentColor; border-right-color: transparent;
  border-radius: 50%; animation: spin .9s linear infinite; }
@keyframes spin { to { transform: rotate(360deg); } }
@media (prefers-reduced-motion: reduce) { [role="status"]::before { animation: none; } }
</style>"""

LOADING = SHELL_HEAD + """<body>
<main id="loading"><p role="status" aria-live="polite">Loading the latest dashboard…</p>
<noscript><a href="report">Open the latest dashboard</a></noscript></main>
<script>
const report = document.createElement("iframe");
report.title = "Android workflow dashboard";
report.hidden = true;
report.addEventListener("load", () => {
  report.hidden = false;
  document.getElementById("loading").remove();
}, {once: true});
report.src = "report";
document.body.append(report);
</script></body></html>"""

FAILED = SHELL_HEAD + """<body><main><p role="alert">The dashboard could not load.</p>
<p><a href="./" target="_top">Try again</a></p></main></body></html>"""


def create_server(options: dict[str, Any]) -> tuple[ThreadingHTTPServer, str]:
    route = f"/{secrets.token_urlsafe(24)}/"

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            # Only the browser at the numeric loopback origin can request a report.
            if self.headers.get("Host") != f"127.0.0.1:{self.server.server_port}":
                return self.send_error(HTTPStatus.NOT_FOUND)
            if self.path == route:
                return self.send_page(HTTPStatus.OK, LOADING)
            if self.path != route + "report":
                return self.send_error(HTTPStatus.NOT_FOUND)
            try:
                report = dashboard.page(dashboard.build(**options), top_links=True)
            except (OSError, ValueError):
                return self.send_page(HTTPStatus.INTERNAL_SERVER_ERROR, FAILED)
            self.send_page(HTTPStatus.OK, report)

        def send_page(self, status: HTTPStatus, page: str) -> None:
            body = page.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("Referrer-Policy", "no-referrer")
            self.send_header("X-Frame-Options", "SAMEORIGIN")
            self.end_headers()
            try:
                self.wfile.write(body)
            except (BrokenPipeError, ConnectionResetError):
                pass  # The browser refreshed before this response arrived.

        def log_message(self, *_: Any) -> None:
            pass

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    return server, f"http://127.0.0.1:{server.server_port}{route}"


def serve(args: Any) -> int:
    if args.format != "html" or args.out:
        raise ValueError("--live serves HTML in the browser and cannot be combined with --out or a non-HTML --format")
    options = dashboard.query(args)
    server, url = create_server(options)
    with server:
        print(json.dumps({"status": "running", "url": url, "mode": "share" if options["share"] else "local"}),
              flush=True)
        if not args.no_open:
            try:
                webbrowser.open(url)
            except webbrowser.Error:
                pass  # The printed URL still works.
        try:
            server.serve_forever()
        except KeyboardInterrupt:
            pass
    return 0
