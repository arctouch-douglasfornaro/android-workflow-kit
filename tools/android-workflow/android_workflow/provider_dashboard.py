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


def _claude_stages(cost: dict) -> dict:
    """An old unpriced stage may contain requests from both providers under the first host seen."""
    return {name: stage for name, stage in (cost.get("stages") or {}).items()
            if stage.get("host") == "claude" and stage.get("model") != "codex"
            and (_amount(stage.get("usd")) is not None or (cost.get("claude_stages_attributed") and stage.get("tokens")))}


def _claude(cost: dict, run: dict) -> dict | None:
    usable = list(_claude_stages(cost).values())
    if not usable:
        return None
    stages = [s for s in (cost.get("stages") or {}).values() if s.get("host") == "claude"]
    tokens = Counter()
    for stage in usable:
        tokens.update(_tokens(stage.get("tokens") or {}))
    amounts = [usd for s in usable if (usd := _amount(s.get("usd"))) is not None]
    return _measurement(run, "claude", tokens, sum(s.get("requests") or 0 for s in usable),
                        {"usd": round(sum(amounts), 4) if amounts else None},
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
    return _measurement({**run, "model_token_kinds": by_model}, "codex", tokens, values.get("requests") or 0,
                        {"usd": priced, "credits": values.get("credits")},
                        partial, sorted(by_model), source)


def compare(records: list[dict], labels: dict[str, dict], archived: tuple[int, list[dict]],
            cutoff: float, app: str | None, workflow: str | None, share: bool,
            codex_usd_per_credit: float | None = None) -> dict:
    from android_workflow.dashboard import SUCCESS, percentile, week_start, when
    from android_workflow import retro

    through, history_rows = archived
    imported_keys = {(r.get("provider"), r.get("match_key")) for r in history_rows if r.get("match_key")}
    rows = []
    stage_rows = []
    attempts = []
    coordination = {}

    def breakdown(row: dict, values: dict, scope: str) -> None:
        for name, item in values.items():
            fields = {k: row[k] for k in ("key", "workflow", "outcome", "at", "source", "scope")}
            if "published_reviews" in row:
                fields["published_reviews"] = row["published_reviews"]
            fields["stage"] = item.get("stage", name)
            if scope == "attempt":
                fields["attempt"] = name
                if not share and item.get("head"):
                    fields["head"] = item["head"]
            if row["provider"] == "codex":
                measure = _codex(item, fields, row["partial"], row["source"])
            else:
                models = item.get("models") or ([item["model"]] if item.get("model") else [])
                if isinstance(models, dict):
                    fields["model_token_kinds"] = models
                measure = _measurement(fields, "claude", item.get("tokens") or {}, item.get("requests") or 0,
                                       item, row["partial"], sorted(models), row["source"])
            (attempts if scope == "attempt" else stage_rows).append(measure)

    def unknown_stage(row: dict) -> None:
        stage_rows.append({**{key: value for key, value in row.items() if key not in {"project", "pr", "ticket"}},
                           "stage": "unattributed"})

    for record in records:
        key = str(record["key"])
        label = {} if share else labels.get(key, {})
        cost = record.get("cost") or {}
        at = cost.get("usage_started_at") or record.get("started_at") or when(record)
        if at < cutoff:
            continue
        run = {"key": key, "ticket_key": record.get("ticket_key") or key, "workflow": record["workflow"],
               "outcome": record["outcome"], "at": at, "measured_at": cost.get("measured_at"),
               "ticket": label.get("ticket"), "project": label.get("project"),
               "pr": label.get("pr"), "scope": "run"}
        open_run = run["outcome"] in {"pr_open", "unfinished", "draft"}
        if run["workflow"] == "review":
            run["published_reviews"] = record.get("published_reviews", int(run["outcome"] == "posted"))
        if (claude := _claude(cost, run)) is not None:
            claude["partial"] |= open_run
            rows.append(claude)
            breakdown(claude, _claude_stages(cost), "stage")
            breakdown(claude, cost.get("attempts") or {}, "attempt")
        codex = cost.get("codex")
        already_imported = ("codex", key) in imported_keys and (record.get("started_at") or at) <= through
        if codex and codex.get("tokens") and not already_imported:
            row = _codex(codex, run, open_run or bool(codex.get("partial") or cost.get("incomplete")), "capture")
            rows.append(row)
            if codex.get("stages"):
                breakdown(row, codex["stages"], "stage")
            else:
                unknown_stage(row)
            breakdown(row, codex.get("attempts") or {}, "attempt")
        for ident, values in ((codex or {}).get("coordination") or {}).items():
            if values["at"] >= cutoff and values["requests"] > (coordination.get(ident) or {}).get("requests", 0):
                coordination[ident] = values

    for ident, values in coordination.items():
        run = {"key": ident, "workflow": "shared", "outcome": "unfinished", "at": values["at"],
               "scope": "coordination"}
        rows.append(_codex(values, run, True, "capture"))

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
        if r["scope"] == "run":
            match_key = r.get("match_key")
            run["ticket_key"] = match_key if isinstance(match_key, str) and KEY.fullmatch(match_key) else ident
        if not share:
            run.update({k: r.get(k) for k in ("ticket", "project", "pr")})
        if r["provider"] == "codex":
            rows.append(_codex(r, run, bool(r.get("partial")), "history"))
        else:
            rows.append(_measurement(run, r["provider"], r["tokens"], r.get("requests") or 0, r,
                                     bool(r.get("partial")), [], "history"))
        unknown_stage(rows[-1])

    def totals(items: list[dict]) -> dict:
        finished = [r for r in items if r["scope"] == "run" and r["outcome"] in SUCCESS and not r["partial"]]
        result = {"measurements": len(items), "runs": sum(r["scope"] == "run" for r in items),
                  "partial": sum(r["partial"] for r in items), "finished": len(finished),
                  "published_reviews": sum(r.get("published_reviews", int(r["outcome"] == "posted"))
                                           for r in items if r["scope"] == "run" and r["workflow"] == "review"),
                  "tokens": sum(r["tokens"] for r in items), "requests": sum(r["requests"] for r in items)}
        kinds = Counter()
        for row in items:
            kinds.update(row["token_kinds"])
        result["token_kinds"] = dict(kinds)
        result["models"] = sorted({name for row in items for name in row["models"]})
        for unit in ESTIMATES:
            values = [r[unit] for r in items if r[unit] is not None]
            completed = [r[unit] for r in finished if r[unit] is not None]
            result[unit] = round(sum(values), 2) if values else None
            result[f"{unit}_measurements"] = len(values)
            result[f"finished_{unit}_median"] = round(median(completed), 2) if completed else None
            result[f"finished_{unit}_p90"] = round(percentile(completed, 0.9), 2) if completed else None
            result[f"finished_{unit}_measurements"] = len(completed)
        published = result["published_reviews"]
        result["observed_usd_per_published_review"] = (
            round(sum(r["usd"] for r in items) / published, 2)
            if published and result["usd_measurements"] == len(items) and all(r["workflow"] == "review" for r in items)
            else None)
        return result

    by_provider = defaultdict(list)
    by_workflow = defaultdict(list)
    by_week = defaultdict(list)
    by_ticket = defaultdict(list)
    for row in [*rows, *stage_rows, *attempts]:
        if row["provider"] == "codex" and codex_usd_per_credit is not None:
            row["usd"] = None if row["credits"] is None else round(row["credits"] * codex_usd_per_credit, 4)
    for row in rows:
        provider = row["provider"]
        by_provider[provider].append(row)
        by_workflow[provider, row["workflow"]].append(row)
        by_week[week_start(row["at"]), provider].append(row)
        if row.get("ticket_key") and row["scope"] == "run":
            by_ticket[provider, row["workflow"], row["ticket_key"]].append(row)
        row["day"] = datetime.fromtimestamp(row.pop("at")).date().isoformat()
    by_stage = defaultdict(list)
    for stage in stage_rows:
        by_stage[stage["provider"], stage["workflow"], stage["stage"]].append(stage)
    for attempt in attempts:
        attempt["day"] = datetime.fromtimestamp(attempt.pop("at")).date().isoformat()
    return {
        "codex_usd_per_credit": codex_usd_per_credit,
        "totals": [{"provider": p, **totals(items)} for p, items in sorted(by_provider.items())],
        "workflows": [{"provider": p, "workflow": w, **totals(items)} for (p, w), items in sorted(by_workflow.items())],
        "weekly": [{"week": week, "provider": p, **totals(items)} for (week, p), items in sorted(by_week.items())],
        "stages": [{"provider": p, "workflow": w, "stage": stage, **totals(items)}
                   for (p, w, stage), items in sorted(by_stage.items())],
        "tickets": [{"provider": p, "workflow": w, "key": key, "ticket": items[0].get("ticket"),
                     "project": items[0].get("project"), **totals(items)}
                    for (p, w, key), items in sorted(by_ticket.items())],
        "attempts": sorted(attempts, key=lambda r: (r["day"], r["key"], r["attempt"]), reverse=True),
        "runs": sorted(rows, key=lambda r: (r["day"], r["key"], r["provider"]), reverse=True),
    }
