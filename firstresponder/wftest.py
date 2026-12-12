"""Checks for changing workflows safely, mainly in CI.

- strict_problems: fills every template of every workflow with a complete
  sample incident and the data its triggers really carry, and reports any
  variable that does not exist (`{{ incident.nmae }}` would otherwise render
  as empty text at run time).
- Workflow tests: scenario files that say "when this happens to an incident
  like this, exactly these workflows run, with these steps". Nothing is sent:
  this uses the same dry run as the web console.
- impact_markdown: what a change does compared with the base branch, for a
  pull request comment.
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import yaml
from jinja2 import StrictUndefined, TemplateError
from jinja2.sandbox import SandboxedEnvironment

from . import events as ev
from . import fields as fieldmod
from .config import RESOLVED, Config, ConfigError, load_config
from .naming import slugify
from .workflows import (MANUAL, PLAIN_TEMPLATES, SCHEDULE, SLACK_TEMPLATES, WorkflowEngine, WorkflowError, _channel,
                        _date, _mention, _mentions, conditions_hold, load_workflows, render)

COMMENT_MARKER = "<!-- firstresponder-workflow-impact -->"
SAMPLE_USER = "U0SAMPLE01"
_T0 = datetime(2026, 1, 1, 12, 0, tzinfo=timezone.utc)
_ISO = "2026-01-01T12:00:00Z"
_TASK = {"id": 1, "incident_id": 1, "title": "Sample task", "assignee": SAMPLE_USER, "due_at": _ISO, "done": False,
         "done_by": None, "done_at": None, "created_by": SAMPLE_USER, "created_at": _ISO}

# What event.data holds for each trigger (kept in step with service.py and retros.py).
EVENT_DATA = {
    ev.DECLARED: {},
    ev.CHANNEL_CREATED: {"channel_id": "C0SAMPLE01", "channel_name": "ir-2026-01-01-security-sample"},
    ev.UPDATED: {"update_number": 1, "changes": {}},
    ev.STATUS_CHANGED: {"from": "investigating", "to": "identified"},
    ev.SEVERITY_CHANGED: {"from": "sev2", "to": "sev1"},
    ev.LEAD_CHANGED: {"from": SAMPLE_USER, "to": "U0SAMPLE02"},
    ev.ROLES_CHANGED: {"changes": {}},
    ev.NOTE_ADDED: {"text": "Sample note"},
    ev.CUSTOM_FIELD_CHANGED: {"field": "sample", "name": "Sample", "from": None, "to": "x"},
    ev.RESOLVED: {"resolution": "Sample resolution", "duration_seconds": 3600},
    ev.TASK_CREATED: {"task": _TASK}, ev.TASK_COMPLETED: {"task": {**_TASK, "done": True}},
    ev.TASK_REOPENED: {"task": _TASK},
    ev.UPDATE_OVERDUE: {"due_at": _ISO, "minutes_late": 10},
    ev.RETRO_STARTED: {"retro_id": 1, "automatic": False, "due_at": _ISO},
    ev.RETRO_SKIPPED: {"retro_id": 1, "reason": "Sample reason"},
    ev.RETRO_COMPLETED: {"retro_id": 1, "responses": 2, "follow_ups": [1, 2]},
    ev.FORM_REQUESTED: {"form": "sample-form", "title": "Sample form", "request_id": 1, "assignee": SAMPLE_USER,
                        "due_at": _ISO},
    ev.FORM_SUBMITTED: {"form": "sample-form", "title": "Sample form", "submission_id": 1, "request_id": None,
                        "answers": {}},
    MANUAL: {}, SCHEDULE: {},
}

# Its own finalize: the run-time ones turn undefined values into "", which is what hides typos.
STRICT = SandboxedEnvironment(finalize=lambda v: "" if v is None else v, autoescape=False, undefined=StrictUndefined)
STRICT.filters.update(mention=_mention, mentions=_mentions, channel=_channel, date=_date)


def _sample_value(f):
    return {"text": "sample", "textarea": "sample", "number": 1, "checkbox": True, "date": "2026-01-01",
            "datetime": _ISO, "select": (f.options or ["x"])[0], "multi_select": list(f.options[:1]),
            "user": SAMPLE_USER, "multi_user": [SAMPLE_USER]}.get(f.type, "sample")


def incident_for(config: Config, spec: dict | None = None) -> dict:
    """An incident in the shape workflows see (incident_dict), from a scenario's incident section.
    With no spec, every field and role is filled in, for template checks."""
    spec = dict(spec or {})
    known = {"name", "summary", "type", "severity", "status", "lead", "declared_by", "private", "custom_fields",
             "roles", "current_status", "next_steps", "resolution"}
    unknown = set(spec) - known
    if unknown:
        raise ConfigError(f"incident: unknown keys {sorted(unknown)}; use {sorted(known)}")
    full = not spec
    type_slug = slugify(str(spec.get("type", config.incident_types[0].slug)))   # data_breach -> data-breach
    sev = slugify(str(spec.get("severity", config.severities[0].slug)))
    status = slugify(str(spec.get("status", config.statuses[0].slug)))
    if config.incident_type(type_slug) is None:
        raise ConfigError(f"incident.type {type_slug!r} is not one of the incident types")
    if config.severity(sev) is None:
        raise ConfigError(f"incident.severity {sev!r} is not one of the severities")
    if config.status(status) is None:
        raise ConfigError(f"incident.status {status!r} is not a status (or 'resolved')")
    values = {}
    if full:
        values = {f.slug: _sample_value(f) for f in config.custom_fields}
    for slug, value in (spec.get("custom_fields") or {}).items():
        f = config.custom_field(str(slug))
        if f is None:
            raise ConfigError(f"incident.custom_fields: there is no custom field {slug!r}")
        try:
            values[f.slug] = fieldmod.coerce(f, value)
        except fieldmod.FieldError as exc:
            raise ConfigError(f"incident.custom_fields.{slug}: {exc}") from None
    roles = {r.slug: SAMPLE_USER for r in config.roles} if full else {}
    for slug, user in (spec.get("roles") or {}).items():
        if slug not in {r.slug for r in config.roles}:
            raise ConfigError(f"incident.roles: there is no role {slug!r}")
        roles[slug] = str(user)
    resolved = status == RESOLVED.slug
    inc = SimpleNamespace(
        id=1, name=str(spec.get("name", "Sample incident")), summary=str(spec.get("summary", "Sample summary")),
        type_slug=type_slug, severity_slug=sev, status_slug=status, lead_id=str(spec.get("lead", SAMPLE_USER)),
        declared_by=str(spec.get("declared_by", spec.get("lead", SAMPLE_USER))), custom_fields=values,
        current_status=str(spec.get("current_status", "Sample status")), next_steps=str(spec.get("next_steps", "")),
        next_update_at=_T0 + timedelta(hours=1), channel_id="C0SAMPLE01",
        channel_name="ir-2026-01-01-sample", zoom_url="https://zoom.us/j/1", update_count=1,
        resolution=str(spec.get("resolution", "Sample resolution" if resolved or full else "")),
        created_at=_T0, resolved_at=_T0 + timedelta(hours=2) if resolved or full else None,
        is_private=bool(spec.get("private", False)),
    )
    return ev.incident_dict(inc, config, roles)


def _engine(workflows, config: Config) -> WorkflowEngine:
    service = SimpleNamespace(config=config, repo=None)
    return WorkflowEngine(workflows=workflows, service=service, session=object(), submit=lambda *a, **k: None)


# ---- strict template check ------------------------------------------------------------------

def _render_strict(value, ctx):
    if isinstance(value, str):
        if "{{" in value or "{%" in value:
            STRICT.from_string(value).render(ctx)
    elif isinstance(value, list):
        for v in value:
            _render_strict(v, ctx)
    elif isinstance(value, dict):
        for v in value.values():
            _render_strict(v, ctx)


def strict_problems(workflows, config: Config) -> list[str]:
    """Templates that refer to something that does not exist for one of the workflow's triggers."""
    incident = incident_for(config)
    engine = _engine((), config)
    problems = []
    for wf in workflows:
        for trigger in wf.triggers:
            ctx = engine.context(incident, {"type": trigger, "actor": SAMPLE_USER,
                                            "data": EVENT_DATA.get(trigger, {})}, wf)
            for i, step in enumerate(wf.steps):
                try:
                    _render_strict(step.params, ctx)
                except TemplateError as exc:
                    problems.append(f"{wf.source}: workflow {wf.id} step {i + 1} ({step.action}), triggered by "
                                    f"{trigger}: {exc.message or exc}")
    return sorted(set(problems))


# ---- scenario tests ---------------------------------------------------------------------------

@dataclass
class Scenario:
    name: str
    source: str
    event: str
    event_data: dict
    incident: dict
    actor: str
    expect: dict


@dataclass
class Outcome:
    runs: list[str] = field(default_factory=list)
    steps: dict = field(default_factory=dict)   # workflow id -> dry-run steps
    error: str | None = None


_SCENARIO_KEYS = {"name", "event", "event_data", "incident", "actor", "expect"}
_EXPECT_KEYS = {"runs", "includes", "excludes", "steps"}


def load_scenarios(paths) -> list[Scenario]:
    files: list[Path] = []
    for p in paths:
        p = Path(p)
        if p.is_dir():
            files += sorted(list(p.glob("*.yaml")) + list(p.glob("*.yml")))
        elif p.is_file():
            files.append(p)
    out = []
    for path in files:
        try:
            docs = [d for d in yaml.safe_load_all(path.read_text(encoding="utf-8-sig")) if d is not None]
        except yaml.YAMLError as exc:
            raise WorkflowError(f"{path.name}: not valid YAML: {exc}") from None
        items = []
        for doc in docs:
            if isinstance(doc, dict) and "scenarios" in doc:
                items += list(doc["scenarios"] or [])
            elif isinstance(doc, list):
                items += doc
            else:
                items.append(doc)
        for i, item in enumerate(items):
            where = f"{path.name} #{i + 1}"
            if not isinstance(item, dict):
                raise WorkflowError(f"{where}: a scenario must be a mapping")
            unknown = set(item) - _SCENARIO_KEYS
            if unknown:
                raise WorkflowError(f"{where}: unknown keys {sorted(unknown)}")
            event = str(item.get("event") or "")
            if event not in EVENT_DATA:
                raise WorkflowError(f"{where}: event must be one of {sorted(EVENT_DATA)}")
            expect = item.get("expect") or {}
            if not isinstance(expect, dict) or not expect or set(expect) - _EXPECT_KEYS:
                raise WorkflowError(f"{where}: expect needs one or more of {sorted(_EXPECT_KEYS)}")
            data = {**EVENT_DATA[event], **(item.get("event_data") or {})}
            out.append(Scenario(name=str(item.get("name") or where), source=path.name, event=event, event_data=data,
                                incident=dict(item.get("incident") or {}), actor=str(item.get("actor") or SAMPLE_USER),
                                expect=expect))
    return out


def evaluate(scenario: Scenario, workflows, config: Config) -> Outcome:
    try:
        incident = incident_for(config, scenario.incident or {"type": config.incident_types[0].slug})
    except ConfigError as exc:
        return Outcome(error=str(exc))
    if scenario.actor.startswith("workflow:"):
        return Outcome()  # changes made by workflows never start workflows
    engine = _engine(workflows, config)
    outcome = Outcome()
    event = {"type": scenario.event, "actor": scenario.actor, "data": scenario.event_data}
    for wf in workflows:
        if not wf.enabled or scenario.event not in wf.triggers:
            continue
        ctx = engine.context(incident, event, wf)
        if conditions_hold(wf.match, wf.rules, ctx):
            outcome.runs.append(wf.id)
            outcome.steps[wf.id] = _rendered_steps(wf, ctx)
    return outcome


def _rendered_steps(wf, ctx) -> list[dict]:
    """Each step with its templates filled in from this scenario (as the run itself would)."""
    out = []
    for step in wf.steps:
        env = SLACK_TEMPLATES if step.action.startswith("slack.") and "text" in step.params else PLAIN_TEMPLATES
        try:
            params = render(env, step.params, ctx)
        except Exception as exc:
            params = {"error": str(exc)}
        out.append({"action": step.action, "params": params})
    return out


def _text(value) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def failures(scenario: Scenario, outcome: Outcome, workflows) -> list[str]:
    if outcome.error:
        return [f"scenario is not valid with these settings: {outcome.error}"]
    known = {w.id for w in workflows}
    exp, ran, out = scenario.expect, set(outcome.runs), []
    named = set(exp.get("runs") or []) | set(exp.get("includes") or []) | set(exp.get("excludes") or []) \
        | set((exp.get("steps") or {}).keys())
    for wid in sorted(named - known):
        out.append(f"there is no workflow {wid!r} (renamed or removed?)")
    if "runs" in exp:
        want = set(exp["runs"] or [])
        for wid in sorted(want - ran):
            out.append(f"expected {wid} to run, but it did not")
        for wid in sorted(ran - want):
            out.append(f"{wid} ran, but the scenario does not expect it")
    for wid in exp.get("includes") or []:
        if wid not in ran and wid in known:
            out.append(f"expected {wid} to run, but it did not")
    for wid in exp.get("excludes") or []:
        if wid in ran:
            out.append(f"{wid} ran, but it should not")
    for wid, want in (exp.get("steps") or {}).items():
        if wid not in outcome.steps:
            continue
        steps = outcome.steps[wid]
        want = want or {}
        if "count" in want and len(steps) != want["count"]:
            out.append(f"{wid}: expected {want['count']} steps, found {len(steps)}")
        if "actions" in want and [s["action"] for s in steps] != list(want["actions"]):
            out.append(f"{wid}: expected actions {list(want['actions'])}, found {[s['action'] for s in steps]}")
        texts = want.get("text_contains") or []
        for t in [texts] if isinstance(texts, str) else texts:
            if str(t) not in _text([s["params"] for s in steps]):
                out.append(f"{wid}: no step contains {t!r}")
        for s in steps:
            if isinstance(s["params"], dict) and "error" in s["params"] and len(s["params"]) == 1:
                out.append(f"{wid}: step {s['action']} could not be filled in: {s['params']['error']}")
    return out


def run_tests(scenarios, workflows, config: Config) -> list[tuple[Scenario, list[str]]]:
    return [(s, failures(s, evaluate(s, workflows, config), workflows)) for s in scenarios]


# ---- impact ------------------------------------------------------------------------------------

def _shape(wf) -> dict:
    return {"name": wf.name, "enabled": wf.enabled, "once_per_incident": wf.once_per_incident,
            "triggers": sorted(wf.triggers), "conditions": [wf.match] + [[r.path, r.op, _text(r.value)] for r in wf.rules],
            "schedule": _text(wf.schedule), "steps": [[s.action, _text(s.params), s.continue_on_error] for s in wf.steps]}


def load_tree(config_path: Path):
    """(config, workflows) for a checkout, or raises ConfigError/WorkflowError."""
    config = load_config(str(config_path))
    return config, load_workflows(config_path.resolve().parent / config.workflows_dir, config)


def impact_markdown(base_config: Path, head_config: Path, tests: list[Path]) -> str:
    lines = [COMMENT_MARKER, "### FirstResponder: what this change does", ""]
    try:
        head_cfg, head_wfs = load_tree(head_config)
    except (ConfigError, WorkflowError) as exc:
        return "\n".join(lines + [f":x: The changed settings or workflows are not valid: `{exc}`"])
    try:
        base_cfg, base_wfs = load_tree(base_config)
    except (ConfigError, WorkflowError, FileNotFoundError, OSError) as exc:
        base_cfg, base_wfs = None, ()
        lines += [f"_The base branch could not be loaded ({exc}); comparing against nothing._", ""]

    base, head = {w.id: w for w in base_wfs}, {w.id: w for w in head_wfs}
    rows = []
    for wid in sorted(set(base) | set(head)):
        if wid not in base:
            rows.append(f"| `{wid}` | added | {', '.join(head[wid].triggers)} |")
        elif wid not in head:
            rows.append(f"| `{wid}` | **removed** | |")
        else:
            a, b = _shape(base[wid]), _shape(head[wid])
            changed = [k.replace("_", " ") for k in a if a[k] != b[k]]
            if changed:
                rows.append(f"| `{wid}` | changed: {', '.join(changed)} | {', '.join(head[wid].triggers)} |")
    if rows:
        lines += ["**Workflows**", "", "| Workflow | Change | Triggers |", "|---|---|---|", *rows, ""]
    else:
        lines += ["No workflow changed.", ""]

    scenarios = load_scenarios(tests) if tests else []
    if scenarios:
        diffs, results = [], run_tests(scenarios, head_wfs, head_cfg)
        for s in scenarios:
            after = evaluate(s, head_wfs, head_cfg)
            before = evaluate(s, base_wfs, base_cfg) if base_cfg else Outcome()
            if before.error and not after.error:
                diffs.append(f"| {s.name} | new scenario: runs {', '.join(f'`{w}`' for w in after.runs) or 'nothing'} |")
                continue
            notes = [f"now runs `{w}`" for w in after.runs if w not in before.runs]
            notes += [f"no longer runs `{w}`" for w in before.runs if w not in after.runs]
            notes += [f"`{w}` steps differ" for w in after.runs if w in before.runs
                      and _text(after.steps[w]) != _text(before.steps[w])]
            if notes:
                diffs.append(f"| {s.name} | {'; '.join(notes)} |")
        failed = [(s, f) for s, f in results if f]
        lines += [f"**Workflow tests:** {len(results) - len(failed)} of {len(results)} pass" +
                  (" :white_check_mark:" if not failed else " :x:"), ""]
        for s, f in failed:
            lines += [f"- **{s.name}** ({s.source}): " + "; ".join(f)]
        if failed:
            lines.append("")
        if diffs:
            lines += ["**Scenarios that behave differently from the base branch**", "", "| Scenario | Difference |",
                      "|---|---|", *diffs, ""]
        else:
            lines += ["Every scenario behaves as it does on the base branch.", ""]
    else:
        lines += ["_No workflow tests found. Add scenarios in `workflow-tests/` to see how changes behave._", ""]
    problems = strict_problems(head_wfs, head_cfg)
    if problems:
        lines += ["**Template problems**", ""] + [f"- {p}" for p in problems] + [""]
    return "\n".join(lines)
