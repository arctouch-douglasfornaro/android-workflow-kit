"""Which forge `origin` is on, told by evidence and never by the host's name: a `gh` login on that host, else
what the host's own API answers. A GitHub Enterprise Server can live on any company name.

Nothing here follows a redirect or sends a credential to a host other than the one asked about.
"""

from __future__ import annotations

import os
import re
import subprocess
import tempfile
import time
from functools import lru_cache
from pathlib import Path
from typing import Any

GITHUB = "github.com"
GITHUB_SSH = {GITHUB, "ssh.github.com"}  # `ssh.github.com`: GitHub's SSH over port 443
URL = re.compile(r"(?:https?|ssh|git)://(?:[^@/\s]+@)?([^:/\s]+)(?::\d+)?/(.+)")
SCP = re.compile(r"(?:[^@/:\s]+@)?([^@/:\s]+):(?!//)/?(.+)")
ASK_SECONDS = 8
RECHECK_SECONDS = 20  # a host with no login is asked again later: the developer may have logged in since
_SEEN: dict[str, tuple[float, dict[str, Any]]] = {}


def parse(url: str) -> tuple[str, str] | None:
    """`(host as written, "owner/name")` of a remote URL. None for a folder on this machine."""
    text = (url or "").strip()
    found = URL.fullmatch(text) or (SCP.fullmatch(text) if "://" not in text else None)
    if not found:
        return None
    return found.group(1).lower(), re.sub(r"(?:\.git)?/*$", "", found.group(2))


def web_host(url: str) -> str | None:
    """The host the repository's pages and API are on. An SSH alias (`git@github-work:owner/repo`) reads as
    the host it stands for in `~/.ssh/config`, as `gh` itself does."""
    found = parse(url)
    if not found:
        return None
    name = found[0]
    if name in GITHUB_SSH:
        return GITHUB
    if url.strip().startswith("http") or _logged_in(name):
        return name
    real = _ssh_host(name)
    if real in GITHUB_SSH:
        return GITHUB
    if real and real != name and not re.fullmatch(r"[\d.]+|.*:.*", real):
        return real
    # An alias this machine's SSH config does not have (the URL is rewritten by `insteadOf`).
    if name.startswith("github.com-") or ("." not in name and "github" in name):
        return GITHUB
    return name


@lru_cache(maxsize=16)
def _ssh_host(name: str) -> str | None:
    try:
        shown = subprocess.run(["ssh", "-G", "--", name], text=True, capture_output=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    found = re.search(r"^hostname (\S+)$", shown.stdout, re.M)
    return found.group(1).lower() if found and shown.returncode == 0 else None


def is_server(host: str) -> bool:
    """A GitHub Enterprise Server: `gh` reads another token variable there and attaches no files. A `ghe.com`
    tenant is GitHub's own cloud."""
    return host != GITHUB and not host.endswith(".ghe.com")


def token_names(host: str) -> tuple[str, str]:
    """The variables `gh` reads a token from for this host."""
    return ("GH_ENTERPRISE_TOKEN", "GITHUB_ENTERPRISE_TOKEN") if is_server(host) else ("GH_TOKEN", "GITHUB_TOKEN")


def host_env(host: str) -> dict[str, str]:
    """What keeps a `gh` call with no repository in it (`gh api …`) on `host`."""
    asked = (os.environ.get("GH_HOST") or GITHUB).lower()
    return {} if host == GITHUB and asked == GITHUB else {"GH_HOST": host}


def _logged_in(host: str) -> bool:
    """A login `gh` keeps for this very host. A token variable is no evidence: `gh` answers it for any host."""
    from android_workflow.watch import _gh

    unset = dict.fromkeys(token_names(host), "")
    try:
        found = _gh(["auth", "token", "--hostname", host], env=unset, timeout=30)
    except ValueError:  # no `gh` on this machine
        return False
    return found.returncode == 0 and bool(found.stdout.strip())


def request(url: str, token: str | None = None, timeout: int = ASK_SECONDS,
            limit: int = 1024 * 1024) -> tuple[int, dict[str, str], bytes]:
    """One GET: `(status, headers in lower case, body)`. A redirect is returned, never followed. It runs `curl`,
    which trusts the company certificates this machine trusts (Python has its own list), without the user's
    `.curlrc`. The token goes in on stdin, so no other process can read it from the command line."""
    quoted = url.replace("\\", "\\\\").replace('"', '\\"')
    config = f'url = "{quoted}"\n' + (f'header = "Authorization: token {token}"\n' if token else "")
    with tempfile.TemporaryDirectory() as folder:
        head, body = Path(folder) / "head", Path(folder) / "body"
        try:
            done = subprocess.run(
                ["curl", "-q", "-sS", "-g", "--proto", "=https", "--max-time", str(timeout), "--max-filesize", str(limit),
                 "--suppress-connect-headers", "-D", str(head), "-o", str(body), "-w", "%{http_code}", "-K", "-"],
                input=config, text=True, capture_output=True, timeout=timeout + 5, check=False)
        except FileNotFoundError as error:
            raise ValueError("`curl` is not installed") from error
        except subprocess.TimeoutExpired as error:
            raise ValueError(f"no answer in {timeout} s") from error
        if done.returncode == 63:
            raise ValueError(f"larger than {limit // (1024 * 1024)} MB")
        if done.returncode != 0:
            raise ValueError(re.sub(r"^curl: \(\d+\) ", "", done.stderr.strip())[-200:] or f"curl exit {done.returncode}")
        lines = head.read_text(encoding="utf-8", errors="replace").splitlines() if head.is_file() else []
        pairs = [line.split(":", 1) for line in lines if ":" in line]
        return (int(done.stdout or 0), {name.strip().lower(): value.strip() for name, value in pairs},
                body.read_bytes() if body.is_file() else b"")


def forge(host: str) -> dict[str, Any]:
    """`{kind, login, evidence}` of a host. `kind`: `github`, `other` (it answered, and not as GitHub) or
    `unknown` (it did not answer, or an answer that does not tell, such as a company sign-in page)."""
    if host == GITHUB:
        return {"kind": "github", "login": True, "evidence": GITHUB}
    at, known = _SEEN.get(host, (0.0, {}))
    if known and (known["login"] or time.monotonic() - at < RECHECK_SECONDS):
        return known
    if _logged_in(host):
        found = {"kind": "github", "login": True, "evidence": f"`gh` is logged in to {host}"}
    elif not is_server(host):
        found = {"kind": "github", "login": False, "evidence": f"{host} is GitHub"}
    elif "gitlab" in host:
        found = {"kind": "other", "login": False, "evidence": f"{host} is not GitHub"}
    else:
        found = _asked(host)
    if found["kind"] == "github" and any(os.environ.get(name) for name in token_names(host)):
        found["login"] = True
    _SEEN[host] = (time.monotonic(), found)
    return found


def _asked(host: str) -> dict[str, Any]:
    try:
        status, headers, _ = request(f"https://{host}/api/v3/meta")
    except ValueError as error:
        return {"kind": "unknown", "login": False, "evidence": f"{host} did not answer ({error})"}
    if any(name.startswith("x-github-") for name in headers):  # sent on every API answer, a 401 included
        return {"kind": "github", "login": False, "evidence": f"{host} is a GitHub Enterprise Server"}
    if status in {200, 400, 404, 405, 410}:
        return {"kind": "other", "login": False, "evidence": f"{host} is not GitHub"}
    return {"kind": "unknown", "login": False, "evidence": f"{host} answered HTTP {status}, which does not tell if it is GitHub"}


def missing(host: str) -> str | None:
    """What stops a PR on this host, for the developer to read. None when nothing known does."""
    from android_workflow.toolenv import find_gh

    found = forge(host)
    login = f"`gh auth login --hostname {host}`"
    if found["kind"] == "other":
        return f"{found['evidence']}, so no PR can be opened there: open the review by hand from the pushed branch"
    if found["kind"] == "github" and found["login"]:
        return None
    if not find_gh():
        return f"{found['evidence']}, and the GitHub CLI (`gh`) is not installed: install it, then run {login}"
    if found["kind"] == "github":
        return f"{found['evidence']}, and `gh` is not logged in there: run {login}"
    return f"{found['evidence']}, and `gh` is not logged in there: check the VPN; if the host is GitHub, run {login}"
