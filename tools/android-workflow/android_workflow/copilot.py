"""What is different when a GitHub Copilot chat drives a ticket (docs/cli-decisions.md → GitHub Copilot).

Experimental."""

from __future__ import annotations

HOST = "copilot"


def active() -> bool:
    from android_workflow.cli import agent_host

    return agent_host() == HOST
