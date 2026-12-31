"""A ticket given as text: which id it gets, its title, and the file that carries the whole text to the run.

The text travels in a file because a shell changes it: between double quotes `$name` disappears and a
piece between backticks runs as a command."""

from __future__ import annotations

import json
import os
import re
import time
from pathlib import Path
from typing import Any

from android_workflow.paths import is_local_ticket, ticket_slug, workflow_root

KEY_FIRST = re.compile(r"[\s#*\[(]*([A-Z][A-Z0-9]{1,9}-\d{1,6})\b[\])*:.\s\-–—]*")
# Written like a key, but usually a version or an algorithm ("API-34 devices crash").
MAYBE_KEYS = ("API-", "SDK-", "ANDROID-", "AGP-", "JDK-", "JAVA-", "AES-", "SHA-", "RSA-", "RFC-", "WCAG-")
TITLE_LIMIT = 72
SOURCE = {"tracker": None, "how": "the developer gave the ticket's text (RUN/ticket-source.md, whole in ticket-spec.json "
                                  "too): that is the ticket; read no tracker"}


def read(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError) as error:
        raise ValueError(f"--description-file {path}: {error}") from None
    if not text:
        raise ValueError(f"--description-file {path} is empty: write the ticket's whole text there first")
    return text


def key_first(text: str) -> str | None:
    """The ticket key the text surely starts with. One further on may be another ticket's."""
    from android_workflow.review import jira_keys

    found = KEY_FIRST.match(text)
    if not found or found.group(1).startswith(MAYBE_KEYS):
        return None
    return next(iter(jira_keys(found.group(1))), None)


def title_of(text: str, ticket: str | None) -> str:
    """The text's first line, without markdown and the ticket's own id, cut at a word. Any other key is part of it."""
    line = next((line for line in text.splitlines() if re.search(r"\w", line)), "")
    key = KEY_FIRST.match(line)
    rest = line[key.end():] if key and key.group(1) == str(ticket or "").upper() else line
    title = re.sub(r"^[\s#>*_\-]+|[\s*_:.]+$", "", rest if re.search(r"\w", rest) else line)
    title = re.sub(r"\s+", " ", title)
    return title if len(title) <= TITLE_LIMIT else title[:TITLE_LIMIT + 1].rsplit(" ", 1)[0][:TITLE_LIMIT].rstrip(" ,;:")


def keep(target: Path, ticket: str, text: str, source: Path | None = None) -> Path:
    """The text under the ticket's own name, so the next pasted ticket does not replace it."""
    path = workflow_root(target) / f"pasted-{ticket_slug(ticket)}.md"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text + "\n", encoding="utf-8")
    if source and source.resolve() != path.resolve() and source.resolve().parent == path.parent.resolve():
        source.unlink(missing_ok=True)
    return path


def new_id(target: Path, now: float | None = None) -> str:
    """`LOCAL-<month, day, hour, minute>`, the next free number when another ticket took it. The empty file
    `keep` fills holds it."""
    folder = workflow_root(target)
    folder.mkdir(parents=True, exist_ok=True)
    number = int(time.strftime("1%m%d%H%M", time.localtime(now)))
    while True:
        ticket = f"LOCAL-{str(number)[1:]}"
        if not (folder / ticket).exists():
            try:
                os.close(os.open(folder / f"pasted-{ticket}.md", os.O_CREAT | os.O_EXCL | os.O_WRONLY))
                return ticket
            except FileExistsError:
                pass
        number += 1


def settle(target: Path, args: Any) -> None:
    """Fill the id, title and description file for a run that brings the ticket's text."""
    from android_workflow.driver import main_of

    text = read(args.description_file) if args.description_file else str(args.description or "").strip()
    if not text:
        if args.no_id:
            raise ValueError("--no-id needs the ticket's text: --description-file FILE")
        return
    if not args.id and not args.no_id:
        args.id = key_first(text)
    main = main_of(target)
    args.id = args.id or new_id(main)
    args.title = args.title or title_of(text, args.id)
    args.description_file, args.description = keep(main, args.id, text, args.description_file), ""


def complete(run_folder: Path, args: Any) -> None:
    """`start` with no title: from the ticket's text, else what the run already has ("continue" in a new chat)."""
    if args.title:
        return
    if args.description_file:
        args.title = title_of(read(args.description_file), args.id)
        return
    try:
        known = json.loads((run_folder / "ticket-spec.json").read_text(encoding="utf-8")).get("ticket") or {}
    except (OSError, ValueError):
        return
    args.title, args.description = known.get("title"), args.description or known.get("description") or ""


def record(run_folder: Path, ticket: str, title: str, text: str) -> None:
    """`RUN/ticket-source.md`, what the agents read as the ticket. One that is there stays."""
    path = run_folder / "ticket-source.md"
    if not path.is_file():
        path.write_text(f"# {ticket} {title}\n\n{text}\n", encoding="utf-8")


def source_of(run_folder: Path, ticket: str, given: bool) -> dict[str, Any] | None:
    """`start`'s `ticket_source` for a ticket that is no tracker's to read."""
    if given or (is_local_ticket(ticket) and (run_folder / "ticket-source.md").is_file()):
        return {"key": ticket, **SOURCE}
    return None
