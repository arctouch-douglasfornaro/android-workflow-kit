"""Dashboard: what the workflows did over a period (runs, outcomes, tokens, US$, time, fix rounds), drawn from
the retro records this machine keeps (`retro.py`), as one self-contained HTML page, Markdown or JSON.

Nothing is measured again here: a record's `cost` comes from `usage.run_cost` at capture time, its `stages`
from stage-metrics.json. A retro record has no ticket or app name (only salted hashes); the office index
(`hub.py`) knows each run's app folder and ticket, so the dashboard joins the two by recomputing the retro key
of every run the office lists. `--share` drops that join: the output then holds hashes and counts only, like the
records themselves. Nothing leaves the machine.
"""
from __future__ import annotations

import html
import json
import math
import os
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Iterable

from android_workflow import provider_dashboard, retro

FORMATS = ("html", "md", "json")
SUCCESS = frozenset({"merged", "posted", "completed"})
OPEN = frozenset({"pr_open", "unfinished"})
TOKEN_KINDS = ("input", "output", "cache_read", "cache_write_5m", "cache_write_1h")
DEVICE_RAN = frozenset({"pass", "partial", "fail", "blocked"})
ROUND_NAMES = {"gate_failures": "gate", "review_changes_requested": "review", "device_not_passed": "device"}
TOP = 5


def out_dir() -> Path:
    from android_workflow.paths import state_home

    return state_home() / "dashboard"


# ---------------------------------------------------------------- which runs, and their names

def when(record: dict[str, Any]) -> int:
    """The moment a run counts at: when it was captured, else when it started."""
    return int(record.get("captured_at") or record.get("started_at") or 0)


def select(store: Path | None, since_days: float | None, workflow: str | None = None, app: str | None = None,
           now: float | None = None) -> list[dict[str, Any]]:
    now = time.time() if now is None else now
    cutoff = now - since_days * 86400 if since_days else 0
    found = [record for record in retro.records(store, None, workflow)
             if when(record) >= cutoff and (app is None or record.get("app") == app)]
    return sorted(found, key=when)


def names(store: Path | None, index_path: Path | None = None) -> dict[str, dict[str, Any]]:
    """Retro key → the ticket, title, project and PR the office index knows for that run. A run whose app
    folder is gone from every worktree of its project, or whose git remote cannot be read, has no name."""
    from android_workflow import hub

    index = hub._json(index_path or hub.hub_dir() / hub.INDEX_JSON)
    apps, runs = index.get("apps") or {}, index.get("runs") or {}
    folder = retro.store_dir(store)
    by_project: dict[str, list[dict[str, Any]]] = defaultdict(list)
    for app in apps.values():
        by_project[str(app.get("project") or app.get("id"))].append(app)
    project_hash: dict[str, str | None] = {}

    def hashed(app: dict[str, Any]) -> str | None:
        project = str(app.get("project") or app.get("id"))
        if project not in project_hash:
            live = [Path(item["path"]) for item in by_project[project] if Path(str(item.get("path") or "")).is_dir()]
            project_hash[project] = retro.app_hash(live[0], folder) if live else None
        return project_hash[project]

    found: dict[str, dict[str, Any]] = {}
    for run in runs.values():
        app = apps.get(run.get("app")) or {}
        app_key = hashed(app) if app else None
        if not app_key or not run.get("ticket"):
            continue
        label = {"ticket": str(run["ticket"]), "title": str(run.get("title") or ""),
                 "project": str(app.get("project_name") or ""), "pr": run.get("pr")}
        for flow in retro.WORKFLOWS:
            found[retro.run_key(app_key, flow, str(run["ticket"]), folder)] = label
        if ident := run.get("development_run_id"):
            found[retro.run_key(app_key, "development", ident, folder)] = label
    return found


# ---------------------------------------------------------------- numbers

def percentile(values: Iterable[float], share: float) -> float | None:
    """Nearest-rank percentile: the smallest value with at least `share` of the values at or below it."""
    ordered = sorted(values)
    if not ordered:
        return None
    return ordered[max(0, math.ceil(share * len(ordered)) - 1)]


def week_start(moment: float) -> str:
    """The Monday (local time) of the week a moment falls in, as YYYY-MM-DD."""
    day = datetime.fromtimestamp(moment).date()
    return (day - timedelta(days=day.weekday())).isoformat()


def _usd(record: dict[str, Any]) -> float | None:
    cost = record.get("cost")
    if not isinstance(cost, dict) or not isinstance(cost.get("usd"), (int, float)):
        return None
    stages = list((cost.get("stages") or {}).values())
    if stages and all(stage.get("host") == "codex" for stage in stages):
        return None  # older captures wrote US$0 for an unpriced Codex-only run
    return float(cost["usd"])


def _wall_seconds(record: dict[str, Any]) -> int | None:
    start, end = record.get("started_at"), record.get("captured_at")
    if not isinstance(start, int) or not isinstance(end, int) or end < start:
        return None
    return max(0, end - start - int(record.get("host_slept_seconds") or 0))


def _spread(values: list[float]) -> dict[str, Any]:
    return {"runs": len(values), "median": percentile(values, 0.5), "p90": percentile(values, 0.9)}


def _round(value: float | None, digits: int = 2) -> float | None:
    return None if value is None else round(value, digits)


def _by_outcome(records: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Measured US$ per outcome, most runs first: a run stopped in minutes costs a fraction of a merged one,
    so one mean over every outcome hides what a finished run costs."""
    groups: dict[str, list[float]] = defaultdict(list)
    for record in records:
        groups[str(record.get("outcome"))].append(_usd(record))
    return {outcome: {"runs": len(values), "median_usd": _round(percentile(values, 0.5)),
                      "mean_usd": _round(sum(values) / len(values)), "p90_usd": _round(percentile(values, 0.9))}
            for outcome, values in sorted(groups.items(), key=lambda pair: (-len(pair[1]), pair[0]))}


def _finished(values: list[float]) -> dict[str, Any]:
    """US$ of the runs that finished (merged, posted, completed): what one done ticket or review costs."""
    return {"finished_runs": len(values), "finished_median_usd": _round(percentile(values, 0.5)),
            "finished_mean_usd": _round(sum(values) / len(values)) if values else None}


def aggregate(found: list[dict[str, Any]], labels: dict[str, dict[str, Any]] | None = None, share: bool = False,
              since_days: float | None = None, now: float | None = None, providers: dict | None = None) -> dict[str, Any]:
    labels = {} if share or labels is None else labels
    now = time.time() if now is None else now
    measured = [record for record in found if _usd(record) is not None]

    outcomes: dict[str, Counter] = defaultdict(Counter)
    for record in found:
        outcomes[str(record.get("workflow"))][str(record.get("outcome"))] += 1
    workflows = {}
    for flow, counts in sorted(outcomes.items()):
        ended = sum(count for outcome, count in counts.items() if outcome not in OPEN)
        good = sum(count for outcome, count in counts.items() if outcome in SUCCESS)
        flow_cost = [_usd(record) for record in measured if record.get("workflow") == flow]
        workflows[flow] = {
            "runs": sum(counts.values()), "outcomes": dict(counts.most_common()),
            "success_rate": _round(good / ended) if ended else None,
            "measured": len(flow_cost), "usd": _round(sum(flow_cost)),
            "mean_usd": _round(sum(flow_cost) / len(flow_cost)) if flow_cost else None,
            "median_usd": _round(percentile(flow_cost, 0.5)),
            "by_outcome": _by_outcome([record for record in measured if record.get("workflow") == flow]),
            **_finished([_usd(record) for record in measured
                         if record.get("workflow") == flow and record.get("outcome") in SUCCESS]),
        }

    stage_usd: Counter = Counter()
    stage_tokens: Counter = Counter()
    kinds: Counter = Counter()
    models: dict[str, Counter] = defaultdict(Counter)
    for record in measured:
        kinds.update((record["cost"].get("codex") or {}).get("tokens") or {})
        for name, stage in (record["cost"].get("stages") or {}).items():
            tokens = stage.get("tokens") or {}
            total = sum(value for value in tokens.values() if isinstance(value, int))
            usd = stage.get("usd") if isinstance(stage.get("usd"), (int, float)) else 0.0
            stage_usd[name] += usd
            stage_tokens[name] += total
            for kind, value in tokens.items():
                kinds[kind] += value if isinstance(value, int) else 0
            model = models[str(stage.get("model") or stage.get("host") or "unknown")]
            model["usd"] += usd
            model["tokens"] += total
            model["stages"] += 1
    total_usd = sum(_usd(record) for record in measured)
    total_tokens = sum(int(record["cost"].get("tokens") or 0) for record in measured)
    orchestrator = stage_usd.get("orchestrator", 0.0)

    top = []
    for record in sorted(measured, key=lambda item: -_usd(item))[:TOP]:
        label = labels.get(str(record.get("key"))) or {}
        top.append({"key": record.get("key"), "workflow": record.get("workflow"), "outcome": record.get("outcome"),
                    "usd": _round(_usd(record)), "ticket": label.get("ticket"), "title": label.get("title"),
                    "project": label.get("project"), "pr": label.get("pr"),
                    "day": datetime.fromtimestamp(when(record)).date().isoformat()})

    wall = [float(value) for value in (_wall_seconds(record) for record in found) if value is not None]
    stage_seconds: dict[str, list[float]] = defaultdict(list)
    for record in found:
        for name, stage in (record.get("stages") or {}).items():
            if isinstance(stage.get("seconds"), (int, float)) and stage["seconds"] > 0:
                stage_seconds[name].append(float(stage["seconds"]))

    development = [record for record in found if record.get("workflow") == "development"]
    rounds = Counter()
    for record in development:
        for key, value in (record.get("rounds") or {}).items() if isinstance(record.get("rounds"), dict) else ():
            if key in ROUND_NAMES and isinstance(value, int):
                rounds[ROUND_NAMES[key]] += value
    questions = sum(count for record in found for name, count in (record.get("decisions") or {}).items()
                    if name.startswith("ask.") and isinstance(count, int))
    device = Counter((record.get("verdicts") or {}).get("device") for record in development)
    device_ran = sum(count for verdict, count in device.items() if verdict in DEVICE_RAN)

    weeks: dict[str, dict[str, Any]] = {}
    for record in found:
        week = weeks.setdefault(week_start(when(record)), {"runs": 0, "usd": defaultdict(float), "tokens": 0})
        week["runs"] += 1
        if _usd(record) is not None:
            week["usd"][str(record.get("workflow"))] += _usd(record)
            week["tokens"] += int(record["cost"].get("tokens") or 0)

    return {
        "generated_at": int(now),
        "mode": "share" if share else "local",
        "since_days": since_days,
        "period": {"from": datetime.fromtimestamp(when(found[0])).date().isoformat() if found else None,
                   "to": datetime.fromtimestamp(when(found[-1])).date().isoformat() if found else None},
        "runs": len(found),
        "apps": len({record.get("app") for record in found}),
        "named": sum(1 for record in found if str(record.get("key")) in labels),
        "workflows": workflows,
        "cost": {
            "measured": len(measured), "unmeasured": len(found) - len(measured),
            "coverage": _round(len(measured) / len(found)) if found else None,
            "usd": _round(total_usd), "mean_usd": _round(total_usd / len(measured)) if measured else None,
            "median_usd": _round(percentile([_usd(record) for record in measured], 0.5)),
            "orchestrator_usd": _round(orchestrator), "agents_usd": _round(sum(stage_usd.values()) - orchestrator),
            "by_stage": {name: {"usd": _round(usd), "mean_usd": _round(usd / len(measured)),
                                "tokens": stage_tokens[name]}
                         for name, usd in sorted(stage_usd.items(), key=lambda pair: -pair[1])},
            "by_model": {name: {"usd": _round(values["usd"]), "tokens": int(values["tokens"]),
                                "stages": int(values["stages"])}
                         for name, values in sorted(models.items(), key=lambda pair: -pair[1]["usd"])},
            "top": top,
        },
        "tokens": {"total": total_tokens, "mean": int(total_tokens / len(measured)) if measured else None,
                   "by_kind": {kind: kinds.get(kind, 0) for kind in TOKEN_KINDS}},
        "time": {
            "wall_minutes": {key: (_round(value / 60, 1) if isinstance(value, float) else value)
                             for key, value in _spread(wall).items()},
            "by_stage": {name: {key: (_round(value / 60, 1) if isinstance(value, float) else value)
                                for key, value in _spread(values).items()}
                         for name, values in sorted(stage_seconds.items(), key=lambda pair: -sum(pair[1]))},
            "slept_hours": _round(sum(int(record.get("host_slept_seconds") or 0) for record in found) / 3600, 1),
        },
        "quality": {
            "fix_rounds": dict(rounds), "questions": questions,
            "drafts": sum(1 for record in development if record.get("draft") or record.get("outcome") == "draft"),
            "device_runs": device_ran, "device_pass": device.get("pass", 0),
            "device_pass_rate": _round(device.get("pass", 0) / device_ran) if device_ran else None,
            "device_verdicts": {str(key): count for key, count in device.most_common() if key},
        },
        "providers": (providers if providers is not None else
                      provider_dashboard.compare(found, labels, (0, []), 0, None, None, share)),
        "weekly": [{"week": week, "runs": values["runs"], "tokens": values["tokens"],
                    "usd": _round(sum(values["usd"].values())),
                    "usd_by_workflow": {flow: _round(usd) for flow, usd in sorted(values["usd"].items())}}
                   for week, values in sorted(weeks.items())],
    }


# ---------------------------------------------------------------- Markdown

def _money(value: Any) -> str:
    return "n/a" if value is None else f"US$ {value:,.2f}"


def _share_text(value: Any) -> str:
    return "n/a" if value is None else f"{value:.0%}"


def _count(value: Any) -> str:
    if value is None:
        return "n/a"
    for size, unit in ((1e9, "B"), (1e6, "M"), (1e3, "k")):
        if abs(value) >= size:
            return f"{value / size:.1f}{unit}"
    return str(value)


def _run_name(item: dict[str, Any]) -> str:
    if item.get("ticket"):
        return f"{item['ticket']} {item.get('title') or ''}".strip()
    return f"run {item.get('key')}"


def _table(head: list[str], rows: list[list[Any]]) -> str:
    lines = ["| " + " | ".join(head) + " |", "|" + "|".join(" --- " for _ in head) + "|"]
    lines += ["| " + " | ".join(str(cell).replace("|", "\\|") for cell in row) + " |" for row in rows]
    return "\n".join(lines)


def _outcome_rows(data: dict[str, Any]) -> list[list[Any]]:
    return [[flow, outcome, item["runs"], _money(item["median_usd"]), _money(item["mean_usd"]), _money(item["p90_usd"])]
            for flow, values in data["workflows"].items() for outcome, item in values.get("by_outcome", {}).items()]


PROVIDER_NOTE = ("Claude uses API list prices. Codex shows Standard credits and a USD benchmark at Enterprise Standard rates. "
                 "Finished percentiles use complete, priced runs.")
CODEX_USD_RATE_CARD = "https://help.openai.com/en/articles/20001415-chatgpt-rate-card-for-enterprise-usd-pricing"
PROVIDER_HEAD = ["Provider", "Workflow", "Runs", "Reviews published", "Partial measurements", "Tokens", "US$ estimate",
                 "USD coverage", "Credits estimate", "Finished median US$", "Finished p90 US$", "Finished USD sample",
                 "Finished median credits", "Observed US$ / published review"]
PROVIDER_RUN_HEAD = ["Date", "Project", "Run", "Workflow", "Outcome", "Provider", "Tokens",
                     "US$ estimate", "Credits estimate", "Coverage", "Measured at"]
PROVIDER_TICKET_HEAD = ["Project", "Ticket", "Workflow", "Provider", "Measured runs", "Partial",
                        "US$ estimate", "Credits estimate"]
PROVIDER_STAGE_HEAD = ["Provider", "Workflow", "Stage", "Models", "Measurements", "Requests", "Uncached input", "Cached input",
                       "Output", "US$ estimate", "Credits estimate"]
PROVIDER_ATTEMPT_HEAD = ["Run date", "Run", "Workflow", "Stage", "Attempt", "Commit", "Provider", "Models", "Requests",
                         "Uncached input", "Cached input", "Output", "US$ estimate", "Credits estimate"]


def _number(value: Any) -> str:
    return "n/a" if value is None else f"{value:,.2f}"


def _provider_summary(providers: dict, section: str) -> list[list[Any]]:
    return [[provider_dashboard.LABELS.get(r["provider"], r["provider"]), r.get("workflow", "All"),
             r["runs"], r["published_reviews"], r["partial"], _count(r["tokens"]), _money(r["usd"]),
             f'{r["usd_measurements"]}/{r["measurements"]}', _number(r["credits"]),
             _money(r["finished_usd_median"]), _money(r["finished_usd_p90"]),
             r["finished_usd_measurements"], _number(r["finished_credits_median"]),
             _money(r["observed_usd_per_published_review"])] for r in providers[section]]


def _provider_usage_cells(row: dict) -> list[Any]:
    tokens = row["token_kinds"]
    uncached = sum(tokens.get(kind, 0) for kind in ("input", "cache_write_5m", "cache_write_1h"))
    return [_count(row["requests"]), _count(uncached), _count(tokens.get("cache_read", 0)),
            _count(tokens.get("output", 0)), _money(row["usd"]), _number(row["credits"])]


def _provider_stages(providers: dict) -> list[list[Any]]:
    return [[provider_dashboard.LABELS.get(r["provider"], r["provider"]), r["workflow"], r["stage"],
             ", ".join(r["models"]), r["measurements"], *_provider_usage_cells(r)] for r in providers["stages"]]


def _provider_attempts(providers: dict) -> list[list[Any]]:
    labels = {(r["provider"], r["key"]): r.get("ticket") for r in providers["runs"]}
    return [[r["day"], labels.get((r["provider"], r["key"])) or r["key"], r["workflow"], r["stage"],
             r["attempt"][:8], (r.get("head") or "")[:12], provider_dashboard.LABELS.get(r["provider"], r["provider"]),
             ", ".join(r["models"]), *_provider_usage_cells(r)] for r in providers["attempts"]]


def _provider_run_row(row: dict) -> list[Any]:
    coverage = "Partial" if row["partial"] else "Attributed"
    if row["scope"] != "run":
        coverage = row["scope"]
    if row["source"] == "history":
        coverage += " · historical"
    reference = row.get("ticket") or row["key"]
    number = (row.get("pr") or "").rstrip("/").rsplit("/", 1)[-1]
    if number.isdigit() and reference != f"PR-{number}":
        reference += f" · #{number}"
    return [row["day"], row.get("project") or "", reference, row["workflow"], row["outcome"],
            provider_dashboard.LABELS.get(row["provider"], row["provider"]), _count(row["tokens"]),
            _money(row["usd"]), _number(row["credits"]), coverage,
            datetime.fromtimestamp(row["measured_at"]).isoformat(sep=" ", timespec="minutes")
            if row.get("measured_at") else ""]


def _provider_tickets(providers: dict) -> list[list[Any]]:
    return [[row.get("project") or "", row.get("ticket") or row["key"], row["workflow"],
             provider_dashboard.LABELS[row["provider"]],
             row["runs"], row["partial"], _money(row["usd"]), _number(row["credits"])]
            for row in providers["tickets"]]


def _provider_weekly(providers: dict) -> list[list[Any]]:
    return [[r["week"], provider_dashboard.LABELS.get(r["provider"], r["provider"]), r["runs"], _count(r["tokens"]),
             _money(r["usd"]), _number(r["credits"])] for r in providers["weekly"]]


def _provider_note(providers: dict) -> str:
    rate = providers["codex_usd_per_credit"]
    if rate is None:
        return PROVIDER_NOTE
    return (f"Claude uses API list prices. Codex uses Standard credits and converts them at the supplied US${rate:g} per credit "
            "where credits are available. Finished percentiles use complete, priced runs.")


def markdown(data: dict[str, Any]) -> str:
    cost, period = data["cost"], data["period"]
    providers = data["providers"]
    parts = [
        "# Android workflow dashboard",
        f"{data['runs']} runs in {data['apps']} app(s), {period['from'] or '-'} to {period['to'] or '-'}"
        f" (last {data['since_days'] or 'all'} days). Mode: {data['mode']}"
        + (" (no ticket, app, branch or PR names)." if data["mode"] == "share" else " (names from the office index)."),
        "## Usage by provider",
        f"{_provider_note(providers)} [Codex USD rate card]({CODEX_USD_RATE_CARD})",
        _table(PROVIDER_HEAD, _provider_summary(providers, "totals") + _provider_summary(providers, "workflows")),
        "### Usage by stage",
        _table(PROVIDER_STAGE_HEAD, _provider_stages(providers)),
        "### Attempt usage",
        _table(PROVIDER_ATTEMPT_HEAD, _provider_attempts(providers)),
        "### Weekly usage by provider",
        _table(["Week", "Provider", "Runs", "Tokens", "US$ estimate", "Credits estimate"], _provider_weekly(providers)),
        "### Run usage by provider",
        _table(PROVIDER_RUN_HEAD, [_provider_run_row(row) for row in providers["runs"]]),
        "### Ticket usage by provider",
        _table(PROVIDER_TICKET_HEAD, _provider_tickets(providers)),
        "## Runs",
        _table(["Workflow", "Runs", "Success", "Outcomes", "Measured", "Total", "Median", "Mean"],
               [[flow, item["runs"], _share_text(item["success_rate"]),
                 ", ".join(f"{name} {count}" for name, count in item["outcomes"].items()),
                 item["measured"], _money(item["usd"]), _money(item["median_usd"]), _money(item["mean_usd"])]
                for flow, item in data["workflows"].items()]),
        "## Cost by outcome",
        _table(["Workflow", "Outcome", "Runs", "Median", "Mean", "p90"], _outcome_rows(data)),
        "## Cost",
        f"{_money(cost['usd'])} over {cost['measured']} measured runs (coverage {_share_text(cost['coverage'])}, "
        f"{cost['unmeasured']} without a cost). Orchestrator {_money(cost['orchestrator_usd'])}, "
        f"agents {_money(cost['agents_usd'])}.",
        _table(["Stage", "Total", "Per measured run", "Tokens"],
               [[name, _money(item["usd"]), _money(item["mean_usd"]), _count(item["tokens"])]
                for name, item in cost["by_stage"].items()]),
        _table(["Model", "Total", "Tokens", "Stage runs"],
               [[name, _money(item["usd"]), _count(item["tokens"]), item["stages"]]
                for name, item in cost["by_model"].items()]),
        "### Most expensive runs",
        _table(["Run", "Workflow", "Outcome", "Day", "Cost"],
               [[_run_name(item), item["workflow"], item["outcome"], item["day"], _money(item["usd"])]
                for item in cost["top"]]),
        "## Tokens",
        f"{_count(data['tokens']['total'])} processed, {_count(data['tokens']['mean'])} per measured run.",
        _table(["Kind", "Tokens"], [[kind, _count(value)] for kind, value in data["tokens"]["by_kind"].items()]),
        "## Time",
        f"End to end (host sleep removed, PR wait included): median {data['time']['wall_minutes']['median']} min, "
        f"p90 {data['time']['wall_minutes']['p90']} min. Host slept {data['time']['slept_hours']} h in total.",
        _table(["Stage", "Runs", "Median (min)", "p90 (min)"],
               [[name, item["runs"], item["median"], item["p90"]] for name, item in data["time"]["by_stage"].items()]),
        "## Quality",
        _table(["Measure", "Value"], [
            ["Fix rounds (gate / review / device)",
             " / ".join(str(data["quality"]["fix_rounds"].get(name, 0)) for name in ("gate", "review", "device"))],
            ["Questions to the developer", data["quality"]["questions"]],
            ["Drafts", data["quality"]["drafts"]],
            ["Device check passed", f"{data['quality']['device_pass']} of {data['quality']['device_runs']} "
                                    f"({_share_text(data['quality']['device_pass_rate'])})"],
        ]),
        "## Weekly",
        _table(["Week of", "Runs", "Cost", "Tokens"],
               [[item["week"], item["runs"], _money(item["usd"]), _count(item["tokens"])] for item in data["weekly"]]),
    ]
    return "\n\n".join(parts) + "\n"


# ---------------------------------------------------------------- HTML

SERIES = {"development": 1, "review": 2, "triage": 3}
STYLE = """
:root{color-scheme:light;--surface:#ffffff;--surface-2:#f6f6f4;--text:#191919;--text-2:#666666;--grid:#e4e4e0;
--s1:#257de0;--s2:#f47230;--s3:#00b894}
@media (prefers-color-scheme:dark){:root{color-scheme:dark;--surface:#191919;--surface-2:#222222;--text:#efefef;
--text-2:#9c9c9c;--grid:#333333;--s1:#338ced;--s2:#e76624;--s3:#00a888}}
*{box-sizing:border-box}body{margin:0;background:var(--surface);color:var(--text);
font:14px/1.45 -apple-system,BlinkMacSystemFont,"Segoe UI",sans-serif}
main{max-width:1080px;margin:0 auto;padding:28px 24px 48px}h1{font-size:22px;margin:0 0 4px}
h2{font-size:16px;margin:32px 0 10px}.sub{color:var(--text-2);margin:0}
.tiles{display:grid;grid-template-columns:repeat(auto-fit,minmax(160px,1fr));gap:12px;margin-top:20px}
.tile{background:var(--surface-2);border-radius:8px;padding:12px 14px}.tile b{display:block;font-size:22px;
font-variant-numeric:tabular-nums}.tile span{color:var(--text-2);font-size:12px}
.grid{display:grid;grid-template-columns:1fr 1fr;gap:24px}@media (max-width:820px){.grid{grid-template-columns:1fr}}
table{border-collapse:collapse;width:100%;font-variant-numeric:tabular-nums}th,td{text-align:left;padding:6px 8px;
border-bottom:1px solid var(--grid)}th{color:var(--text-2);font-weight:500;font-size:12px}td.n,th.n{text-align:right}
td.n{white-space:nowrap}
.legend{display:flex;gap:16px;color:var(--text-2);font-size:12px;margin:4px 0 8px}.legend i{display:inline-block;
width:10px;height:10px;border-radius:2px;margin-right:6px;vertical-align:-1px}
svg text{fill:var(--text-2);font-size:11px}svg .val{fill:var(--text)}svg rect.bar:hover{opacity:.8}
.c1{fill:var(--s1);background:var(--s1)}.c2{fill:var(--s2);background:var(--s2)}.c3{fill:var(--s3);background:var(--s3)}
.note{color:var(--text-2);font-size:12px}
.scroll{overflow:auto}.provider-filters{display:flex;gap:12px;align-items:end;flex-wrap:wrap;margin:12px 0}
.provider-filters label{display:grid;gap:4px;font-size:12px;color:var(--text-2)}
.provider-filters input,.provider-filters select{font:inherit;color:var(--text);background:var(--surface);
border:1px solid var(--grid);padding:6px 8px;border-radius:4px}
.provider-run-list{max-height:420px}
.provider-run-list thead{position:sticky;top:0;background:var(--surface)}
details>summary{cursor:pointer;margin:14px 0;color:var(--text)}
"""


def _esc(value: Any) -> str:
    return html.escape("" if value is None else str(value))


def _bar_path(x: float, y: float, width: float, height: float, radius: float = 4.0) -> str:
    """A bar rounded only at its data end (the top), anchored square on the baseline."""
    radius = min(radius, width / 2, height)
    return (f"M{x:.1f},{y + height:.1f}V{y + radius:.1f}Q{x:.1f},{y:.1f} {x + radius:.1f},{y:.1f}"
            f"H{x + width - radius:.1f}Q{x + width:.1f},{y:.1f} {x + width:.1f},{y + radius:.1f}V{y + height:.1f}Z")


def nice_ceiling(value: float, ticks: int = 4) -> float:
    """The smallest round step times `ticks` that holds the value, so the axis reads in round numbers."""
    if value <= 0:
        return float(ticks)
    raw = value / ticks
    power = 10 ** math.floor(math.log10(raw))
    step = next(factor * power for factor in (1, 1.25, 1.5, 2, 2.5, 3, 4, 5, 7.5, 10) if factor * power >= raw)
    return step * ticks


def weekly_svg(weekly: list[dict[str, Any]]) -> str:
    if not weekly:
        return '<p class="note">No runs in this period.</p>'
    width, height, left, bottom, top = 520, 220, 52, 26, 10
    peak = nice_ceiling(max((item["usd"] or 0) for item in weekly))
    step = (width - left - 8) / len(weekly)
    bar = max(6.0, min(36.0, step * 0.6))
    plot = height - bottom - top
    out = [f'<svg viewBox="0 0 {width} {height}" width="100%" role="img" aria-label="Cost per week, by workflow">']
    for tick in range(5):
        value = peak * tick / 4
        y = top + plot - plot * tick / 4
        out.append(f'<line x1="{left}" x2="{width}" y1="{y:.1f}" y2="{y:.1f}" stroke="var(--grid)"/>'
                   f'<text x="{left - 6}" y="{y + 4:.1f}" text-anchor="end">${value:,.0f}</text>')
    for position, item in enumerate(weekly):
        x = left + step * position + (step - bar) / 2
        base = top + plot
        flows = [(flow, usd) for flow, usd in item["usd_by_workflow"].items() if usd]
        for index, (flow, usd) in enumerate(flows):
            size = plot * usd / peak
            gap = 2 if index else 0
            shape = _bar_path(x, base - size, bar, max(size - gap, 0.5)) if index == len(flows) - 1 else None
            tip = f"{_esc(item['week'])} · {flow}: US$ {usd:,.2f}"
            if shape:
                out.append(f'<path class="bar c{SERIES.get(flow, 1)}" d="{shape}"><title>{tip}</title></path>')
            else:
                out.append(f'<rect class="bar c{SERIES.get(flow, 1)}" x="{x:.1f}" y="{base - size:.1f}" width="{bar:.1f}" '
                           f'height="{max(size - gap, 0.5):.1f}"><title>{tip}</title></rect>')
            base -= size
        out.append(f'<rect x="{left + step * position:.1f}" y="{top}" width="{step:.1f}" height="{plot}" fill="transparent">'
                   f'<title>Week of {_esc(item["week"])}: {item["runs"]} runs, US$ {item["usd"] or 0:,.2f}</title></rect>')
        if len(weekly) <= 12 or position % math.ceil(len(weekly) / 12) == 0:
            out.append(f'<text x="{x + bar / 2:.1f}" y="{height - 8}" text-anchor="middle">{_esc(item["week"][5:])}</text>')
    out.append("</svg>")
    return "".join(out)


def stages_svg(by_stage: dict[str, dict[str, Any]]) -> str:
    rows = [(name, item["mean_usd"] or 0.0) for name, item in by_stage.items()][:10]
    if not rows:
        return '<p class="note">No measured cost in this period.</p>'
    width, row, label, right = 520, 24, 110, 70
    peak = max(value for _, value in rows) or 1.0
    out = [f'<svg viewBox="0 0 {width} {row * len(rows) + 4}" width="100%" role="img" '
           f'aria-label="Mean cost per measured run, by stage">']
    for index, (name, value) in enumerate(rows):
        y = index * row + 4
        size = max((width - label - right) * value / peak, 1.0)
        out.append(f'<text x="{label - 8}" y="{y + 13}" text-anchor="end">{_esc(name)}</text>'
                   f'<path class="bar c1" d="M{label},{y + 2}H{label + size - 4:.1f}Q{label + size:.1f},{y + 2} '
                   f'{label + size:.1f},{y + 6}V{y + 14}Q{label + size:.1f},{y + 18} {label + size - 4:.1f},{y + 18}'
                   f'H{label}Z"><title>{_esc(name)}: US$ {value:,.2f} per run</title></path>'
                   f'<text class="val" x="{label + size + 6:.1f}" y="{y + 14}">${value:,.2f}</text>')
    out.append("</svg>")
    return "".join(out)


def _html_table(head: list[str], rows: list[list[Any]], numeric: Iterable[int] = ()) -> str:
    numeric = set(numeric)
    cells = "".join(f'<th{" class=n" if index in numeric else ""}>{_esc(name)}</th>' for index, name in enumerate(head))
    body = "".join("<tr>" + "".join(f'<td{" class=n" if index in numeric else ""}>{_esc(cell)}</td>'
                                    for index, cell in enumerate(row)) + "</tr>" for row in rows)
    return f"<table><thead><tr>{cells}</tr></thead><tbody>{body}</tbody></table>"


def _provider_html(providers: dict, share: bool) -> str:
    rows = providers["runs"]
    summary = _provider_summary(providers, "totals") + _provider_summary(providers, "workflows")
    weekly = _html_table(["Week", "Provider", "Runs", "Tokens", "US$ estimate", "Credits estimate"],
                         _provider_weekly(providers), {2, 3, 4, 5})
    content = ['<h2>Usage by provider</h2>', f'<p class="note">{_esc(_provider_note(providers))} '
               f'<a href="{CODEX_USD_RATE_CARD}">Codex USD rate card</a></p>']
    if not rows:
        return "".join(content) + '<p class="note">No attributed usage in this period.</p>'
    stages = _html_table(PROVIDER_STAGE_HEAD, _provider_stages(providers), range(4, len(PROVIDER_STAGE_HEAD)))
    content += [f'<div class="scroll">{_html_table(PROVIDER_HEAD, summary, range(2, len(PROVIDER_HEAD)))}</div>',
                f'<h3>Usage by stage</h3><div class="scroll">{stages}</div>',
                f'<details><summary>Weekly usage by provider</summary><div class="scroll">{weekly}</div></details>',
                '<h3>Run usage by provider</h3>']
    if providers["attempts"]:
        attempt_table = _html_table(PROVIDER_ATTEMPT_HEAD, _provider_attempts(providers),
                                    range(8, len(PROVIDER_ATTEMPT_HEAD)))
        attempt_content = f'<div class="scroll provider-run-list">{attempt_table}</div>'
    else:
        attempt_content = '<p class="note">Attempt usage appears after the driver records a launch.</p>'
    content.insert(-1, f'<details><summary>Attempt usage</summary>{attempt_content}</details>')
    if providers["tickets"]:
        tickets = _html_table(PROVIDER_TICKET_HEAD, _provider_tickets(providers), {4, 5, 6, 7})
        content.insert(-1, f'<details><summary>Ticket usage by provider</summary><div class="scroll">{tickets}</div></details>')
    headers = "".join(f"<th>{_esc(col)}</th>" for col in PROVIDER_RUN_HEAD)
    body = []
    for row in rows:
        columns = [_esc(cell) for cell in _provider_run_row(row)]
        pr = row.get("pr", "") or ""
        if pr.startswith("https://") and not share:
            columns[2] = f'<a href="{_esc(pr)}">{columns[2]}</a>'
        body.append(f'<tr data-provider="{_esc(row["provider"])}" data-flow="{_esc(row["workflow"])}">'
                    + "".join(f'<td{" class=n" if i in (6, 7, 8) else ""}>{col}</td>'
                              for i, col in enumerate(columns)) + "</tr>")
    if not share:
        provider_options = "".join(f'<option value="{_esc(p)}">{_esc(provider_dashboard.LABELS.get(p, p))}</option>'
                                   for p in sorted({r["provider"] for r in rows}))
        flow_options = "".join(f'<option>{_esc(w)}</option>' for w in sorted({r["workflow"] for r in rows}))
        content += [
            '<div class="provider-filters" id="provider-filters" hidden>'
            f'<label>Provider<select id="provider-filter"><option value="">All</option>{provider_options}</select></label>'
            f'<label>Workflow<select id="flow-filter"><option value="">All</option>{flow_options}</select></label>'
            '<label>Search runs<input id="run-query" type="search"></label>'
            '<span id="visible-runs" class="note" aria-live="polite"></span></div>',
        ]
    content.append(f'<div class="scroll provider-run-list"><table id="provider-runs"><thead><tr>{headers}</tr></thead>'
                   f'<tbody>{"".join(body)}</tbody></table></div>')
    if not share:
        content.append("""<script>
const filters = document.querySelector("#provider-filters");
const provider = document.querySelector("#provider-filter");
const flow = document.querySelector("#flow-filter");
const query = document.querySelector("#run-query");
const results = [...document.querySelectorAll("#provider-runs tbody tr")];
function filterRuns() {
  const text = query.value.trim().toLowerCase();
  let visible = 0;
  for (const row of results) {
    row.hidden = Boolean((provider.value && row.dataset.provider !== provider.value)
        || (flow.value && row.dataset.flow !== flow.value) || !row.textContent.toLowerCase().includes(text));
    if (!row.hidden) visible++;
  }
  document.querySelector("#visible-runs").textContent = visible + " of " + results.length + " measurements";
}
filters.hidden = false;
filters.addEventListener("input", filterRuns);
filterRuns();
</script>""")
    return "".join(content)


def page(data: dict[str, Any], *, top_links: bool = False) -> str:
    cost, quality, period = data["cost"], data["quality"], data["period"]
    flows = [flow for flow in SERIES if any(flow in item["usd_by_workflow"] for item in data["weekly"])]
    tiles = [
        (data["runs"], "runs"),
        (_money(cost["usd"]), f"total, {cost['measured']} measured runs"),
        *[(_money(item["finished_median_usd"]), f"median per finished {flow} run ({item['finished_runs']})")
          for flow, item in data["workflows"].items() if item["finished_runs"]],
        (_money(cost["median_usd"]), "median per measured run, any workflow or outcome"),
        (_share_text(cost["coverage"]), "runs with a measured cost"),
        (_share_text(quality["device_pass_rate"]), "device checks passed"),
        (f"{data['time']['wall_minutes']['median'] or 'n/a'} min", "median run, end to end"),
    ]
    top_rows = []
    for item in cost["top"]:
        name = _run_name(item)
        top_rows.append([name if len(name) <= 80 else name[:77] + "…", item["workflow"], item["outcome"], item["day"],
                         _money(item["usd"])])
    mode = ("Share mode: no ticket, app, branch or PR names." if data["mode"] == "share"
            else "Local mode: ticket names come from the office index on this machine.")
    sections = [
        f"<h1>Android workflow dashboard</h1><p class=sub>{data['runs']} runs in {data['apps']} app(s), "
        f"{_esc(period['from'] or '-')} to {_esc(period['to'] or '-')} (last {_esc(data['since_days'] or 'all')} days). "
        f"{_esc(mode)}</p>",
        _provider_html(data["providers"], data["mode"] == "share"),
        "<h2>Workflow metrics</h2><p class=note>Dollar figures below are the captured API estimates.</p>",
        '<div class="tiles">' + "".join(f'<div class="tile"><b>{_esc(value)}</b><span>{_esc(text)}</span></div>'
                                        for value, text in tiles) + "</div>",
        '<div class="grid"><section><h2>Cost per week</h2><div class="legend">'
        + "".join(f'<span><i class="c{SERIES[flow]}"></i>{flow}</span>' for flow in flows)
        + "</div>" + weekly_svg(data["weekly"]) + "</section>"
        "<section><h2>Mean cost per measured run, by stage</h2>" + stages_svg(cost["by_stage"])
        + f'<p class="note">Orchestrator {_esc(_money(cost["orchestrator_usd"]))} · agents '
          f'{_esc(_money(cost["agents_usd"]))}</p></section></div>',
        "<h2>Runs</h2>" + _html_table(
            ["Workflow", "Runs", "Success", "Outcomes", "Measured", "Total", "Median", "Mean"],
            [[flow, item["runs"], _share_text(item["success_rate"]),
              ", ".join(f"{name} {count}" for name, count in item["outcomes"].items()), item["measured"],
              _money(item["usd"]), _money(item["median_usd"]), _money(item["mean_usd"])]
             for flow, item in data["workflows"].items()], numeric=(1, 2, 4, 5, 6, 7)),
        "<h2>Cost by outcome</h2>" + _html_table(["Workflow", "Outcome", "Runs", "Median", "Mean", "p90"],
                                                  _outcome_rows(data), numeric=(2, 3, 4, 5))
        + '<p class="note">Runs that stop before a PR cost a fraction of a merged one: read a finished run\'s '
          'cost from its own row.</p>',
        "<h2>Most expensive runs</h2>" + _html_table(["Run", "Workflow", "Outcome", "Day", "Cost"], top_rows,
                                                      numeric=(4,)),
        '<div class="grid"><section><h2>Cost by model</h2>' + _html_table(
            ["Model", "Total", "Tokens", "Stage runs"],
            [[name, _money(item["usd"]), _count(item["tokens"]), item["stages"]]
             for name, item in cost["by_model"].items()], numeric=(1, 2, 3))
        + "</section><section><h2>Tokens by kind</h2>" + _html_table(
            ["Kind", "Tokens"], [[kind, _count(value)] for kind, value in data["tokens"]["by_kind"].items()],
            numeric=(1,))
        + f'<p class="note">{_esc(_count(data["tokens"]["total"]))} processed, '
          f'{_esc(_count(data["tokens"]["mean"]))} per measured run.</p></section></div>',
        '<div class="grid"><section><h2>Time per stage</h2>' + _html_table(
            ["Stage", "Runs", "Median (min)", "p90 (min)"],
            [[name, item["runs"], item["median"], item["p90"]] for name, item in data["time"]["by_stage"].items()],
            numeric=(1, 2, 3))
        + f'<p class="note">End to end, host sleep removed and PR wait included: median '
          f'{_esc(data["time"]["wall_minutes"]["median"])} min, p90 {_esc(data["time"]["wall_minutes"]["p90"])} min.</p>'
        + "</section><section><h2>Quality</h2>" + _html_table(["Measure", "Value"], [
            ["Fix rounds: gate", quality["fix_rounds"].get("gate", 0)],
            ["Fix rounds: review", quality["fix_rounds"].get("review", 0)],
            ["Fix rounds: device", quality["fix_rounds"].get("device", 0)],
            ["Questions to the developer", quality["questions"]],
            ["Drafts", quality["drafts"]],
            ["Device check passed", f"{quality['device_pass']} of {quality['device_runs']}"],
        ], numeric=(1,)) + "</section></div>",
        "<h2>Weekly</h2>" + _html_table(
            ["Week of", "Runs", "Cost", "Tokens"],
            [[item["week"], item["runs"], _money(item["usd"]), _count(item["tokens"])] for item in data["weekly"]],
            numeric=(1, 2, 3)),
    ]
    return ("<!DOCTYPE html><html lang=en><head><meta charset=utf-8>"
            "<meta name=viewport content='width=device-width,initial-scale=1'>"
            + ('<base target="_top">' if top_links else "")
            + f"<title>Android workflow dashboard</title><style>{STYLE}</style></head><body><main>"
            + "".join(sections) + "</main></body></html>\n")


# ---------------------------------------------------------------- command

def build(store: Path | None = None, since_days: float | None = 30, workflow: str | None = None,
          app: Path | None = None, share: bool = False, now: float | None = None,
          index_path: Path | None = None, codex_usd_per_credit: float | None = None) -> dict[str, Any]:
    now = time.time() if now is None else now
    folder = retro.store_dir(store)
    app_key = retro.app_hash(Path(app), folder) if app else None
    found = select(store, since_days, workflow, app_key, now)
    labels = {} if share else names(store, index_path)
    for record in found:
        ticket = labels.get(record.get("ticket_key"))
        if ticket and record["key"] not in labels:
            labels[record["key"]] = {**ticket, "pr": None}
    cutoff = now - since_days * 86400 if since_days else 0
    providers = provider_dashboard.compare(found, labels, provider_dashboard.history(folder), cutoff, app_key, workflow,
                                           share, codex_usd_per_credit)
    return aggregate(found, labels, share=share, since_days=since_days, now=now, providers=providers)


def render(data: dict[str, Any], fmt: str) -> str:
    if fmt == "html":
        return page(data)
    if fmt == "md":
        return markdown(data)
    return json.dumps(data, indent=2, ensure_ascii=False) + "\n"


def query(args: Any) -> dict[str, Any]:
    rate = getattr(args, "codex_usd_per_credit", None)
    if rate is not None and (not math.isfinite(rate) or rate <= 0):
        raise ValueError("--codex-usd-per-credit must be a positive finite number")
    return {"store": getattr(args, "store", None), "since_days": getattr(args, "since", 30) or None,
            "workflow": getattr(args, "workflow", None), "app": getattr(args, "app", None),
            "share": bool(getattr(args, "share", False)), "codex_usd_per_credit": rate}


def run(args: Any) -> tuple[dict[str, Any], int]:
    fmt = getattr(args, "format", None) or "html"
    if fmt not in FORMATS:
        raise ValueError(f"--format must be one of {', '.join(FORMATS)}")
    try:
        options = query(args)
    except ValueError as error:
        return {"status": "error", "why": str(error)}, 2
    data = build(**options)
    path = Path(args.out).expanduser() if getattr(args, "out", None) else \
        out_dir() / f"dashboard{'-share' if data['mode'] == 'share' else ''}.{fmt}"
    path.parent.mkdir(parents=True, exist_ok=True)
    temporary = path.with_name(f".{path.name}.{os.getpid()}.tmp")
    temporary.write_text(render(data, fmt), encoding="utf-8")
    os.replace(temporary, path)
    url = path.resolve().as_uri()
    opened = False
    if fmt == "html" and not getattr(args, "no_open", False):
        import webbrowser

        try:
            opened = bool(webbrowser.open(url))
        except Exception:  # noqa: BLE001 - a sandboxed host cannot open a browser: the link is in the answer
            opened = False
    return {"dashboard": str(path), "url": url, "opened": opened, "format": fmt, "mode": data["mode"], "runs": data["runs"],
            "named": data["named"], "usd": data["cost"]["usd"], "measured": data["cost"]["measured"],
            "period": data["period"]}, 0
