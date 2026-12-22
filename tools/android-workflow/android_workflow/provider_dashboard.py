"""Measurements by provider. Costs with different units stay in separate series."""
from __future__ import annotations

import json
import math
import re
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from statistics import median

from android_workflow import codex_usage

HISTORY_FILE = "provider-history.json"
LABELS = {"claude": "Claude", "codex": "Codex"}
ESTIMATES = ("usd", "credits")
KEY = re.compile(r"[0-9a-f]{16}")
SCOPES = {"run", "driver", "coordination", "watch", "review stage"}
TOKEN_KINDS = {"input", "cache_read", "output", "cache_write_5m", "cache_write_1h"}


def history(folder: Path) -> tuple[int, list[dict]]:
    try:
        value = json.loads((folder / HISTORY_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return 0, []
    if not isinstance(value, dict) or value.get("schema_version") != 1:
        return 0, []
    through = value.get("through")
    if not isinstance(through, int):
        return 0, []
    rows = value.get("rows")
    return through, [row for row in rows if isinstance(row, dict)] if isinstance(rows, list) else []


def _amount(value: object) -> float | None:
    return float(value) if isinstance(value, (int, float)) and math.isfinite(value) and value >= 0 else None


def _tokens(value: dict) -> dict:
    return {k: v for k, v in value.items() if k in TOKEN_KINDS and type(v) is int and v >= 0}


def _measurement(run: dict, provider: str, tokens: dict, requests: int, estimates: dict, partial: bool,
                 models: list[str], source: str) -> dict:
    tokens = _tokens(tokens)
    return {**run, "provider": provider, "tokens": sum(tokens.values()), "token_kinds": tokens, "requests": requests,
            **{unit: _amount(estimates.get(unit)) for unit in ESTIMATES},
            "models": models, "partial": partial, "source": source}


def _claude(cost: dict, run: dict) -> dict | None:
    stages = [s for s in (cost.get("stages") or {}).values() if s.get("host") == "claude"]
    # A legacy unpriced stage may combine Claude and Codex under the first host seen.
    usable = [s for s in stages if s.get("model") != "codex" and _amount(s.get("usd")) is not None]
    if not usable:
        return None
    tokens = Counter()
    for stage in usable:
        tokens.update(_tokens(stage.get("tokens") or {}))
    amounts = [s["usd"] for s in usable]
    return _measurement(run, "claude", tokens, sum(s.get("requests") or 0 for s in usable),
                        {"usd": round(sum(amounts), 4)},
                        bool(cost.get("incomplete") or len(amounts) != len(stages)),
                        sorted({s["model"] for s in usable if s.get("model")}), "capture")


def _codex(values: dict, run: dict, partial: bool, source: str) -> dict:
    models = values.get("models")
    by_model = {model: _tokens(tokens) for model, tokens in models.items()
                if codex_usage.MODEL.fullmatch(model) and isinstance(tokens, dict)} if isinstance(models, dict) else {}
    tokens = _tokens(values["tokens"])
    # Only publish a dollar estimate when the model breakdown covers the measured token volume.
    complete = all(sum(counts.get(kind, 0) for counts in by_model.values()) == tokens.get(kind, 0)
                   for kind in TOKEN_KINDS)
    priced = codex_usage.estimate(by_model, codex_usage.USD_RATES) if complete else None
    return _measurement(run, "codex", tokens, values.get("requests") or 0,
                        {"usd": priced, "credits": values.get("credits")},
                        partial, sorted(by_model), source)


def compare(records: list[dict], labels: dict[str, dict], archived: tuple[int, list[dict]],
            cutoff: float, app: str | None, workflow: str | None, share: bool,
            codex_usd_per_credit: float | None = None) -> dict:
    from android_workflow.dashboard import SUCCESS, week_start, when
    from android_workflow import retro

    through, history_rows = archived
    imported_keys = {(r.get("provider"), r.get("match_key")) for r in history_rows if r.get("match_key")}
    rows = []
    for record in records:
        key = str(record["key"])
        label = {} if share else labels.get(key, {})
        at = record.get("started_at") or when(record)
        if at < cutoff:
            continue
        run = {"key": key, "workflow": record["workflow"], "outcome": record["outcome"], "at": at,
               "ticket": label.get("ticket"), "project": label.get("project"),
               "pr": label.get("pr"), "scope": "run"}
        cost = record.get("cost") or {}
        if (claude := _claude(cost, run)) is not None:
            rows.append(claude)
        codex = cost.get("codex")
        already_imported = ("codex", key) in imported_keys and (record.get("started_at") or at) <= through
        if codex and not already_imported:
            rows.append(_codex(codex, run, bool(codex.get("partial")), "capture"))

    seen = set()
    for r in history_rows:
        at = r.get("at")
        ident = r.get("key")
        if not isinstance(ident, str) or not KEY.fullmatch(ident) or not isinstance(at, int) or ident in seen:
            continue
        if not cutoff <= at <= through or r.get("workflow") not in retro.WORKFLOWS:
            continue
        if r.get("outcome") not in retro.OUTCOMES or r.get("scope") not in SCOPES:
            continue
        if (app is not None and r.get("app") != app) or (workflow is not None and r.get("workflow") != workflow):
            continue
        if r.get("provider") not in LABELS or not isinstance(r.get("tokens"), dict):
            continue
        seen.add(ident)
        run = {k: r.get(k) for k in ("key", "workflow", "outcome", "at", "scope")}
        if not share:
            run.update({k: r.get(k) for k in ("ticket", "project", "pr")})
        if r["provider"] == "codex":
            rows.append(_codex(r, run, bool(r.get("partial")), "history"))
        else:
            rows.append(_measurement(run, r["provider"], r["tokens"], r.get("requests") or 0, r,
                                     bool(r.get("partial")), [], "history"))

    def totals(items: list[dict]) -> dict:
        finished = [r for r in items if r["scope"] == "run" and r["outcome"] in SUCCESS and not r["partial"]]
        result = {"measurements": len(items), "runs": sum(r["scope"] == "run" for r in items),
                  "partial": sum(r["partial"] for r in items), "finished": len(finished),
                  "tokens": sum(r["tokens"] for r in items), "requests": sum(r["requests"] for r in items)}
        for unit in ESTIMATES:
            values = [r[unit] for r in items if r[unit] is not None]
            completed = [r[unit] for r in finished if r[unit] is not None]
            result[unit] = round(sum(values), 2) if values else None
            result[f"{unit}_measurements"] = len(values)
            result[f"finished_{unit}_median"] = round(median(completed), 2) if completed else None
        return result

    by_provider = defaultdict(list)
    by_workflow = defaultdict(list)
    by_week = defaultdict(list)
    for row in rows:
        provider = row["provider"]
        if provider == "codex" and codex_usd_per_credit is not None:
            row["usd"] = None if row["credits"] is None else round(row["credits"] * codex_usd_per_credit, 4)
        by_provider[provider].append(row)
        by_workflow[provider, row["workflow"]].append(row)
        by_week[week_start(row["at"]), provider].append(row)
        row["day"] = datetime.fromtimestamp(row.pop("at")).date().isoformat()
    return {
        "codex_usd_per_credit": codex_usd_per_credit,
        "totals": [{"provider": p, **totals(items)} for p, items in sorted(by_provider.items())],
        "workflows": [{"provider": p, "workflow": w, **totals(items)} for (p, w), items in sorted(by_workflow.items())],
        "weekly": [{"week": week, "provider": p, **totals(items)} for (week, p), items in sorted(by_week.items())],
        "runs": sorted(rows, key=lambda r: (r["day"], r["key"], r["provider"]), reverse=True),
    }
