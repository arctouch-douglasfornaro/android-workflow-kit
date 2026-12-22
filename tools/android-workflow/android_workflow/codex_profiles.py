"""Model and effort from the same role files Codex uses for native agents."""
from __future__ import annotations

import re
from pathlib import Path

AGENTS = Path(__file__).resolve().parents[3] / ".codex" / "agents"
ROLE = re.compile(r"aw-[a-z-]+")
SETTING = re.compile(r"""^(model|model_reasoning_effort)\s*=\s*["']([a-z0-9.-]+)["']\s*(?:#.*)?$""", re.M)


def profile(role: str) -> tuple[str, str]:
    if not ROLE.fullmatch(role):
        raise ValueError(f"invalid Codex workflow role {role!r}")
    try:
        definition = (AGENTS / f"{role}.toml").read_text(encoding="utf-8")
    except OSError as error:
        raise ValueError(f"no Codex profile for {role}") from error
    # The kit's TOMLs keep the two scalar settings above the multiline instructions.
    values = dict(SETTING.findall(definition.partition("\ndeveloper_instructions")[0]))
    if "model" not in values or "model_reasoning_effort" not in values:
        raise ValueError(f"{role} needs model and model_reasoning_effort in its Codex profile")
    return values["model"], values["model_reasoning_effort"]
