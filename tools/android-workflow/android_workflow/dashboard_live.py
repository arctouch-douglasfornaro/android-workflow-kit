"""A file-backed dashboard updated by the same commands that save captures."""
from __future__ import annotations

import json
import fcntl
import hashlib
import os
import webbrowser
from pathlib import Path
from typing import Any

from android_workflow import dashboard, retro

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
<p id="retry" hidden><a href="./index.html">Try again</a></p>
<noscript>Enable JavaScript to load the latest dashboard.</noscript></main>
<script>
const source = document.createElement("script");
function showError() {
  const status = document.querySelector("[role=status]");
  status.textContent = "The dashboard could not load.";
  status.setAttribute("role", "alert");
  document.getElementById("retry").hidden = false;
}
source.addEventListener("load", () => {
  if (typeof window.dashboardHtml !== "string") {
    showError();
    return;
  }
  const report = document.createElement("iframe");
  report.title = "Android workflow dashboard";
  report.hidden = true;
  report.addEventListener("load", () => {
    report.hidden = false;
    document.getElementById("loading").remove();
  }, {once: true});
  report.srcdoc = window.dashboardHtml;
  document.body.append(report);
}, {once: true});
source.addEventListener("error", showError, {once: true});
source.src = "report.js?" + Date.now();
document.head.append(source);
</script></body></html>"""


def _root() -> Path:
    return dashboard.out_dir() / "live"


def _write(path: Path, value: str) -> None:
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(value, encoding="utf-8")
    os.replace(temporary, path)


def _render(folder: Path, options: dict[str, Any]) -> None:
    # Captures in different worktrees serialize the read and write of this view.
    with (folder / ".refresh.lock").open("a") as lock:
        fcntl.flock(lock, fcntl.LOCK_EX)
        html = dashboard.page(dashboard.build(**options), top_links=True)
        _write(folder / "report.js", "window.dashboardHtml = " + json.dumps(html) + ";\n")


def refresh(store: Path, workflow: str) -> None:
    """Update views of this store. A report error must not fail a saved capture."""
    for config in _root().glob("*/options.json"):
        try:
            options = json.loads(config.read_text(encoding="utf-8"))
            if options["store"] == str(store.resolve()) and options["workflow"] in (None, workflow):
                _render(config.parent, options)
        except (OSError, ValueError, TypeError, KeyError):
            continue


def run(args: Any) -> tuple[dict[str, Any], int]:
    if args.format != "html" or args.out:
        raise ValueError("--live requires HTML and uses its own output folder")
    options = dashboard.query(args)
    options["store"] = str(retro.store_dir(options["store"]).resolve())
    if options["app"] is not None:
        options["app"] = str(options["app"].resolve())
    config = json.dumps(options, sort_keys=True)
    folder = _root() / hashlib.sha256(config.encode()).hexdigest()[:16]
    folder.mkdir(parents=True, exist_ok=True)
    _write(folder / "options.json", config)
    _render(folder, options)
    path = folder / "index.html"
    _write(path, LOADING)
    url = path.resolve().as_uri()
    opened = False
    if not args.no_open:
        try:
            opened = bool(webbrowser.open(url))
        except (OSError, webbrowser.Error):
            pass
    return {"dashboard": str(path), "url": url, "opened": opened, "format": "html", "live": True,
            "mode": "share" if options["share"] else "local"}, 0
