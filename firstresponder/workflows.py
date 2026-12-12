"""Workflows: YAML rules of the form "when <trigger> and <conditions>, do <steps>".

    id: sev1-security-escalation          # unique; lowercase letters, numbers, hyphens
    name: Escalate SEV1 security incidents
    enabled: true                         # default true
    once_per_incident: false              # true: run at most once per incident (failed runs don't count)
    triggers: [incident.declared, incident.severity_changed]   # event types, or "manual"
    when:                                 # optional; omit to run on every trigger
      match: all                          # all | any | none
      rules:
        - {field: incident.type, is: security}
        - {field: incident.severity, is: [sev1, sev2]}
        - {field: incident.custom_fields.customer_impact, is: true}
    steps:
      - action: slack.post_message
        text: "SEV1: {{ incident.name }} led by {{ incident.lead | mention }}"
      - action: http.request
        url: https://pager.example.com/hook
        json: {summary: "{{ incident.identifier }}"}
        continue_on_error: true

Files live in the workflows directory (workflows_dir in firstresponder.yaml).
Every file is validated when FirstResponder starts; a mistake stops startup
with a message naming the file, workflow and step.

Runs happen in the background after the change that triggered them, and each
run is recorded with a log of its steps. Changes made by a workflow are
attributed to "workflow:<id>" and never trigger other workflows, so
workflows cannot set each other off in loops.
"""

from __future__ import annotations

import logging
import os
import re
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Callable

import yaml
from jinja2 import TemplateSyntaxError, Undefined
from jinja2.sandbox import SandboxedEnvironment
from markupsafe import Markup

from . import events as ev
from . import fields, messages
from .config import Config, ConfigError
from .naming import slugify

log = logging.getLogger(__name__)

MANUAL = "manual"
SCHEDULE = "schedule"
TRIGGERS = ev.EVENT_TYPES + (MANUAL, SCHEDULE)
ACTOR_PREFIX = "workflow:"
OPERATORS = ("is", "is_not", "contains_any", "contains_all", "contains_none", "is_set", "gt", "gte", "lt", "lte")
_ID = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")
_SLACK_USER = re.compile(r"^[UW][A-Z0-9]{2,}$")
_SLACK_CHANNEL = re.compile(r"^[CG][A-Z0-9]{5,}$")
_ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_LOCAL_HTTP = re.compile(r"^http://(localhost|127\.0\.0\.1)(:\d+)?(/|$)")


class WorkflowError(ConfigError):
    pass


class StepError(Exception):
    """A step could not do its job; the message goes into the run log."""


# ---- templates ----------------------------------------------------------------

def _finalize_slack(value):
    """Everything inserted into a Slack message is escaped, unless a filter
    (mention, channel, date) deliberately produced Slack markup."""
    if value is None or isinstance(value, Undefined):
        return ""
    if isinstance(value, Markup):
        return value
    if isinstance(value, list):
        value = ", ".join(str(v) for v in value)
    return messages.escape(str(value))


def _finalize_plain(value):
    if value is None or isinstance(value, Undefined):
        return ""
    return value


def _mention(user):
    return Markup(messages.mention(user)) if user else ""


def _mentions(users):
    return Markup(", ".join(messages.mention(u) for u in users or []))


def _channel(channel_id):
    return Markup(f"<#{channel_id}>") if channel_id else ""


def _date(value):
    if not value:
        return ""
    return Markup(messages.slack_date(datetime.fromisoformat(str(value).replace("Z", "+00:00"))))


SLACK_TEMPLATES = SandboxedEnvironment(finalize=_finalize_slack, autoescape=False)
PLAIN_TEMPLATES = SandboxedEnvironment(finalize=_finalize_plain, autoescape=False)
for _env in (SLACK_TEMPLATES, PLAIN_TEMPLATES):
    _env.filters.update(mention=_mention, mentions=_mentions, channel=_channel, date=_date)


def render(env: SandboxedEnvironment, value, ctx: dict):
    """Render every string inside value (recursing into lists and dicts)."""
    if isinstance(value, str):
        return env.from_string(value).render(ctx) if ("{{" in value or "{%" in value) else value
    if isinstance(value, list):
        return [render(env, v, ctx) for v in value]
    if isinstance(value, dict):
        return {k: render(env, v, ctx) for k, v in value.items()}
    return value


def _check_templates(value, where: str) -> None:
    if isinstance(value, str):
        try:
            SLACK_TEMPLATES.parse(value)
        except TemplateSyntaxError as exc:
            raise WorkflowError(f"{where}: template error: {exc.message}") from None
    elif isinstance(value, list):
        for i, v in enumerate(value):
            _check_templates(v, f"{where}[{i}]")
    elif isinstance(value, dict):
        for k, v in value.items():
            _check_templates(v, f"{where}.{k}")


# ---- conditions ---------------------------------------------------------------

@dataclass(frozen=True)
class Rule:
    path: str
    op: str
    value: Any


def lookup(ctx: dict, path: str):
    """Follow a dotted path through the context. {slug, name} objects (type,
    severity, status) compare by slug."""
    cur: Any = ctx
    for part in path.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return None
    if isinstance(cur, dict) and "slug" in cur:
        return cur["slug"]
    return cur


def _number(value) -> float | None:
    return value if isinstance(value, (int, float)) and not isinstance(value, bool) else None


def check(rule: Rule, ctx: dict) -> bool:
    value, want = lookup(ctx, rule.path), rule.value
    wanted = want if isinstance(want, list) else [want]
    have = value if isinstance(value, list) else ([] if value is None else [value])
    if rule.op == "is":
        return sorted(map(str, value)) == sorted(map(str, wanted)) if isinstance(value, list) else value in wanted
    if rule.op == "is_not":
        return not check(Rule(rule.path, "is", want), ctx)
    if rule.op == "contains_any":
        return any(v in have for v in wanted)
    if rule.op == "contains_all":
        return all(v in have for v in wanted)
    if rule.op == "contains_none":
        return not any(v in have for v in wanted)
    if rule.op == "is_set":
        return (value not in (None, "", [])) == bool(want)
    n = _number(value)
    if n is None:
        return False
    return {"gt": n > want, "gte": n >= want, "lt": n < want, "lte": n <= want}[rule.op]


def conditions_hold(match: str, rules: tuple[Rule, ...], ctx: dict) -> bool:
    results = [check(r, ctx) for r in rules]
    if match == "any":
        return any(results) if results else True
    if match == "none":
        return not any(results)
    return all(results)


# ---- actions ------------------------------------------------------------------

@dataclass(frozen=True)
class Action:
    required: tuple[str, ...]
    optional: tuple[str, ...]
    run: Callable


def _users(engine, ctx, raw, *, allow_emails=True) -> list[str]:
    users = []
    for item in render(PLAIN_TEMPLATES, raw or [], ctx):
        for value in (item if isinstance(item, list) else [item]):
            value = str(value).strip()
            if not value:
                continue
            if not (_SLACK_USER.match(value) or (allow_emails and "@" in value)):
                raise StepError(f"{value!r} is not a Slack user ID or email address")
            users.append(value)
    return users


def _channel_for(ctx, params) -> str:
    channel = params.get("channel", "incident")
    if channel == "incident":
        channel = ((ctx["incident"] or {}).get("slack_channel") or {}).get("id")
        if not channel:
            raise StepError("the incident has no Slack channel")
    return channel


def _slack_message(engine, ctx, params, incident_id):
    channel = _channel_for(ctx, params)
    text = render(SLACK_TEMPLATES, params["text"], ctx)
    engine.service.slack.chat_postMessage(channel=channel, text=text)
    return f"posted to {channel}"


def _slack_dm(engine, ctx, params, incident_id):
    notes: list[str] = []
    users = engine.service._resolve_users(tuple(_users(engine, ctx, params["users"])), notes)
    text = render(SLACK_TEMPLATES, params["text"], ctx)
    for user in users:
        engine.service.slack.chat_postMessage(channel=user, text=text)
    if notes:
        raise StepError("; ".join(notes))
    return f"sent to {len(users)} people"


def _slack_invite(engine, ctx, params, incident_id):
    channel = _channel_for(ctx, {})
    notes: list[str] = []
    users = engine.service._resolve_users(tuple(_users(engine, ctx, params.get("users"))), notes)
    groups = tuple(str(g).lstrip("@") for g in render(PLAIN_TEMPLATES, params.get("groups") or [], ctx))
    users += engine.service._expand_groups(groups, notes)
    notes += engine.service._add_members(channel, users)
    if notes:
        raise StepError("; ".join(notes))
    return f"invited {len(set(users))} people"


def _slack_bookmark(engine, ctx, params, incident_id):
    channel = _channel_for(ctx, {})
    url = render(PLAIN_TEMPLATES, params["url"], ctx)
    if not str(url).startswith(("https://", "http://")):
        raise StepError(f"bookmark url must start with https:// (got {url!r})")
    engine.service.slack.bookmarks_add(channel_id=channel, title=render(PLAIN_TEMPLATES, params["title"], ctx),
                                       type="link", link=url)
    return "bookmarked"


def _add_note(engine, ctx, params, incident_id):
    engine.service.add_note(incident_id, render(PLAIN_TEMPLATES, params["text"], ctx), engine.actor)
    return "noted"


def _set_field(engine, ctx, params, incident_id):
    value = render(PLAIN_TEMPLATES, params["value"], ctx)
    engine.service.set_field(incident_id, params["field"], value, engine.actor)
    return f"set {params['field']}"


def _assign_role(engine, ctx, params, incident_id):
    user = render(PLAIN_TEMPLATES, params["user"], ctx)
    if not _SLACK_USER.match(str(user)):
        raise StepError(f"{user!r} is not a Slack user ID")
    role = params["role"]
    if role == "lead":
        engine.service.set_lead(incident_id, user, engine.actor)
    else:
        assignments = dict(engine.service.roles(incident_id))
        assignments[role] = user
        assignments["lead"] = engine.service.repo.get(incident_id).lead_id
        engine.service.assign_roles(incident_id, assignments, engine.actor)
    return f"{role} -> {user}"


def _add_task(engine, ctx, params, incident_id):
    from datetime import timedelta

    assignee = render(PLAIN_TEMPLATES, params.get("assignee") or "", ctx) or None
    if assignee and not _SLACK_USER.match(str(assignee)):
        raise StepError(f"{assignee!r} is not a Slack user ID")
    due = None
    if params.get("due_in_hours") is not None:
        due = engine.service.clock() + timedelta(hours=params["due_in_hours"])
    task = engine.service.add_task(incident_id, render(PLAIN_TEMPLATES, params["title"], ctx), engine.actor,
                                   assignee=assignee, due_at=due)
    return f"task {task.id}"


PAGERDUTY_URL = "https://events.pagerduty.com/v2/enqueue"
PD_SEVERITIES = ("critical", "error", "warning", "info")
_JIRA_KEY = re.compile(r"^[A-Z][A-Z0-9_]+-\d+$")


def _secret(engine, name: str) -> str:
    value = engine.env.get(name)
    if not value:
        raise StepError(f"environment variable {name} is not set")
    return value


def _pagerduty(engine, ctx, params, incident_id):
    """PagerDuty Events API v2: trigger, acknowledge or resolve an alert (pages per your PagerDuty rules)."""
    action = params.get("event_action", "trigger")
    body = {
        "routing_key": _secret(engine, params["routing_key_env"]),
        "event_action": action,
        "dedup_key": str(render(PLAIN_TEMPLATES, params.get("dedup_key", "{{ incident.identifier }}"), ctx))[:255],
    }
    if action == "trigger":
        severity = str(render(PLAIN_TEMPLATES, params.get("severity", "critical"), ctx)).strip().lower()
        if severity not in PD_SEVERITIES:
            raise StepError(f"severity must be one of {', '.join(PD_SEVERITIES)} (got {severity!r})")
        body["payload"] = {
            "summary": str(render(PLAIN_TEMPLATES, params["summary"], ctx))[:1024],
            "source": str(render(PLAIN_TEMPLATES, params.get("source", "FirstResponder"), ctx))[:255],
            "severity": severity,
            "custom_details": {"incident": (ctx.get("incident") or {}).get("identifier")},
        }
        url = engine.service.web_url(engine.service.repo.get(incident_id)) if incident_id else None
        if url:
            body["links"] = [{"href": url, "text": "FirstResponder incident"}]
    resp = engine.session.post(PAGERDUTY_URL, json=body, timeout=10, allow_redirects=False,
                               headers={"User-Agent": "FirstResponder-Workflows/1"})
    if resp.status_code not in (200, 202):
        raise StepError(f"PagerDuty answered HTTP {resp.status_code}")
    return f"PagerDuty {action} ({body['dedup_key']})"


def _adf(text: str) -> dict:
    """Plain text as an Atlassian Document (one paragraph per line)."""
    paragraphs = [{"type": "paragraph", "content": [{"type": "text", "text": line}]}
                  for line in str(text).splitlines() if line.strip()]
    return {"type": "doc", "version": 1, "content": paragraphs or [{"type": "paragraph", "content": []}]}


def _jira(engine, ctx, params, incident_id):
    """Create a Jira Cloud issue; post the link in the channel and bookmark it."""
    import base64

    base = str(params["base_url"]).rstrip("/")
    auth = base64.b64encode(f"{_secret(engine, params['email_env'])}:{_secret(engine, params['token_env'])}"
                            .encode()).decode()
    issue = {
        "project": {"key": params["project"]},
        "issuetype": {"name": params.get("issue_type", "Task")},
        "summary": str(render(PLAIN_TEMPLATES, params["summary"], ctx)).replace("\n", " ")[:250],
        "description": _adf(render(PLAIN_TEMPLATES, params.get("description", ""), ctx)),
    }
    if params.get("labels"):
        issue["labels"] = [str(label) for label in params["labels"]]
    resp = engine.session.post(f"{base}/rest/api/3/issue", json={"fields": issue}, timeout=15,
                               allow_redirects=False, headers={"Authorization": f"Basic {auth}",
                                                               "Accept": "application/json",
                                                               "User-Agent": "FirstResponder-Workflows/1"})
    if resp.status_code != 201:
        raise StepError(f"Jira answered HTTP {resp.status_code}")
    key = str((resp.json() or {}).get("key", ""))
    if not _JIRA_KEY.match(key):
        raise StepError("Jira did not return an issue key")
    _announce_issue(engine, incident_id, params, "Jira", key, f"{base}/browse/{key}")
    return f"created {key}"


def _announce_issue(engine, incident_id, params, system: str, key: str, link: str) -> None:
    """Post a new ticket's link in the channel, bookmark it, and save its key to a custom field."""
    inc = engine.service.repo.get(incident_id) if incident_id else None
    if params.get("post_link", True) and inc and inc.channel_id:
        engine.service.slack.chat_postMessage(channel=inc.channel_id,
                                              text=f":ticket: {system} issue <{link}|{key}> created.")
        try:
            engine.service.slack.bookmarks_add(channel_id=inc.channel_id, title=f"{system} {key}", type="link",
                                               link=link)
        except Exception:
            pass
    if params.get("save_to_field") and inc:
        engine.service.set_field(incident_id, params["save_to_field"], key, engine.actor)


OPSGENIE_URLS = {"us": "https://api.opsgenie.com", "eu": "https://api.eu.opsgenie.com"}
OPSGENIE_PRIORITIES = ("P1", "P2", "P3", "P4", "P5")
OPSGENIE_RESPONDER_TYPES = ("team", "user", "escalation", "schedule")


def _opsgenie(engine, ctx, params, incident_id):
    """Opsgenie Alert API: create an alert (which pages per your Opsgenie rules), or acknowledge or close it."""
    from urllib.parse import quote

    base = OPSGENIE_URLS[params.get("region", "us")]
    action = params.get("alert_action", "create")
    alias = str(render(PLAIN_TEMPLATES, params.get("alias", "{{ incident.identifier }}"), ctx)).strip()[:512]
    if not alias:
        raise StepError("the alias is empty")
    headers = {"Authorization": f"GenieKey {_secret(engine, params['api_key_env'])}",
               "User-Agent": "FirstResponder-Workflows/1"}
    if action == "create":
        priority = str(render(PLAIN_TEMPLATES, params.get("priority", "P3"), ctx)).strip().upper()
        if priority not in OPSGENIE_PRIORITIES:
            raise StepError(f"priority must be one of {', '.join(OPSGENIE_PRIORITIES)} (got {priority!r})")
        body = {"message": str(render(PLAIN_TEMPLATES, params["message"], ctx)).replace("\n", " ")[:130],
                "alias": alias, "priority": priority, "source": "FirstResponder",
                "description": str(render(PLAIN_TEMPLATES, params.get("description", ""), ctx))[:15000],
                "details": {"incident": str((ctx.get("incident") or {}).get("identifier") or "")}}
        url = engine.service.web_url(engine.service.repo.get(incident_id)) if incident_id else None
        if url:
            body["details"]["link"] = url
        if params.get("tags"):
            body["tags"] = [str(render(PLAIN_TEMPLATES, t, ctx))[:50] for t in params["tags"]][:20]
        if params.get("responders"):
            body["responders"] = [dict(r) for r in params["responders"]]
        endpoint = f"{base}/v2/alerts"
    else:
        body = {"source": "FirstResponder", "user": "FirstResponder",
                "note": str(render(PLAIN_TEMPLATES, params.get("note", ""), ctx))[:25000]}
        endpoint = f"{base}/v2/alerts/{quote(alias, safe='')}/{action}?identifierType=alias"
    resp = engine.session.post(endpoint, json=body, timeout=10, allow_redirects=False, headers=headers)
    if resp.status_code != 202:
        raise StepError(f"Opsgenie answered HTTP {resp.status_code}")
    return f"Opsgenie {action} ({alias})"


LINEAR_URL = "https://api.linear.app/graphql"
LINEAR_CREATE = ("mutation FirstResponderIssue($input: IssueCreateInput!) "
                 "{ issueCreate(input: $input) { success issue { id identifier url } } }")
_LINEAR_KEY = re.compile(r"^[A-Z][A-Z0-9]{0,9}-\d+$")
_UUID = re.compile(r"^[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}$")


def _linear(engine, ctx, params, incident_id):
    """Create a Linear issue; post the link in the channel and bookmark it."""
    key = _secret(engine, params["api_key_env"])
    auth = key if key.startswith("lin_api_") else f"Bearer {key}"   # personal API key, or an OAuth token
    issue = {"teamId": params["team_id"],
             "title": str(render(PLAIN_TEMPLATES, params["title"], ctx)).replace("\n", " ")[:255],
             "description": str(render(PLAIN_TEMPLATES, params.get("description", ""), ctx))}
    if params.get("priority") is not None:
        issue["priority"] = int(params["priority"])
    if params.get("label_ids"):
        issue["labelIds"] = list(params["label_ids"])
    if params.get("project_id"):
        issue["projectId"] = params["project_id"]
    resp = engine.session.post(LINEAR_URL, json={"query": LINEAR_CREATE, "variables": {"input": issue}},
                               timeout=15, allow_redirects=False,
                               headers={"Authorization": auth, "Content-Type": "application/json",
                                        "User-Agent": "FirstResponder-Workflows/1"})
    if resp.status_code != 200:
        raise StepError(f"Linear answered HTTP {resp.status_code}")
    data = resp.json() or {}
    if data.get("errors"):
        raise StepError(f"Linear refused the issue: {str(data['errors'][0].get('message', ''))[:200]}")
    created = ((data.get("data") or {}).get("issueCreate") or {})
    found = created.get("issue") or {}
    ident, link = str(found.get("identifier", "")), str(found.get("url", ""))
    if not created.get("success") or not _LINEAR_KEY.match(ident) or not link.startswith("https://linear.app/"):
        raise StepError("Linear did not return an issue")
    _announce_issue(engine, incident_id, params, "Linear", ident, link)
    return f"created {ident}"


def _attach_runbook(engine, ctx, params, incident_id):
    flow = getattr(engine.service, "runbooks", None)
    if flow is None:
        raise StepError("runbooks are not set up")
    if not incident_id:
        raise StepError("this trigger has no incident")
    if params["runbook"] in engine.service.repo.runbooks_attached(incident_id):
        return f"{params['runbook']} was already attached"
    tasks = flow.attach(incident_id, params["runbook"], engine.actor)
    return f"attached {params['runbook']} ({len(tasks)} steps)"


def _request_form(engine, ctx, params, incident_id):
    from datetime import timedelta

    forms = getattr(engine.service, "forms", None)
    if forms is None:
        raise StepError("forms are not set up")
    assignee = str(render(PLAIN_TEMPLATES, params.get("assignee") or "", ctx)).strip() or None
    if assignee and not (assignee == "lead" or assignee.startswith("role:") or _SLACK_USER.match(assignee)):
        raise StepError(f"{assignee!r} is not a Slack user ID, lead or role:<slug>")
    due = engine.service.clock() + timedelta(hours=params["due_in_hours"]) if params.get("due_in_hours") else None
    req = forms.request(params["form"], incident_id, requested_by=engine.actor, assignee=assignee, due_at=due,
                        note=str(render(PLAIN_TEMPLATES, params.get("note") or "", ctx)))
    return f"requested {params['form']} (request {req.id})"


def _http(engine, ctx, params, incident_id):
    url = render(PLAIN_TEMPLATES, params["url"], ctx)
    if not (str(url).startswith("https://") or _LOCAL_HTTP.match(str(url))):
        raise StepError("url must use https://")
    headers = {"User-Agent": "FirstResponder-Workflows/1"}
    headers.update({k: str(v) for k, v in render(PLAIN_TEMPLATES, params.get("headers") or {}, ctx).items()})
    for header, env_name in (params.get("headers_from_env") or {}).items():
        secret = engine.env.get(env_name)
        if not secret:
            raise StepError(f"environment variable {env_name} is not set")
        headers[header] = secret
    kwargs = {"headers": headers, "timeout": params.get("timeout", 10), "allow_redirects": False}
    if "json" in params:
        kwargs["json"] = render(PLAIN_TEMPLATES, params["json"], ctx)
    elif "body" in params:
        kwargs["data"] = str(render(PLAIN_TEMPLATES, params["body"], ctx)).encode()
    resp = engine.session.request(params.get("method", "POST"), url, **kwargs)
    if not 200 <= resp.status_code < 300:
        raise StepError(f"HTTP {resp.status_code}")
    return f"HTTP {resp.status_code}"


ACTIONS: dict[str, Action] = {
    "slack.post_message": Action(("text",), ("channel",), _slack_message),
    "slack.dm": Action(("users", "text"), (), _slack_dm),
    "slack.invite": Action((), ("users", "groups"), _slack_invite),
    "slack.add_bookmark": Action(("title", "url"), (), _slack_bookmark),
    "incident.add_note": Action(("text",), (), _add_note),
    "incident.set_field": Action(("field", "value"), (), _set_field),
    "incident.assign_role": Action(("role", "user"), (), _assign_role),
    "incident.add_task": Action(("title",), ("assignee", "due_in_hours"), _add_task),
    "incident.request_form": Action(("form",), ("assignee", "due_in_hours", "note"), _request_form),
    "incident.attach_runbook": Action(("runbook",), (), _attach_runbook),
    "opsgenie.alert": Action(("api_key_env",), ("alert_action", "message", "alias", "priority", "description",
                                                "responders", "tags", "note", "region"), _opsgenie),
    "linear.create_issue": Action(("api_key_env", "team_id", "title"),
                                  ("description", "priority", "label_ids", "project_id", "post_link",
                                   "save_to_field"), _linear),
    "pagerduty.event": Action(("routing_key_env",), ("summary", "severity", "event_action", "dedup_key", "source"),
                              _pagerduty),
    "jira.create_issue": Action(("base_url", "project", "summary", "email_env", "token_env"),
                                ("issue_type", "description", "labels", "post_link", "save_to_field"), _jira),
    "http.request": Action(("url",), ("method", "headers", "headers_from_env", "json", "body", "timeout"), _http),
}


# ---- definitions ----------------------------------------------------------------

@dataclass(frozen=True)
class Schedule:
    """For triggers: [schedule]. While the incident is open, run every N
    minutes, or once N minutes after the anchor (declare or the last update;
    a new update re-arms it)."""

    every_minutes: int | None = None
    after_minutes: int | None = None
    since: str = "declared"  # declared | last_update


def _parse_schedule(raw, where: str) -> Schedule:
    if not isinstance(raw, dict) or set(raw) - {"every_minutes", "after_minutes", "since"}:
        raise WorkflowError(f"{where}.schedule takes every_minutes or after_minutes, and since")
    every, after = raw.get("every_minutes"), raw.get("after_minutes")
    if (every is None) == (after is None):
        raise WorkflowError(f"{where}.schedule needs exactly one of every_minutes and after_minutes")
    value = every if every is not None else after
    if isinstance(value, bool) or not isinstance(value, int) or not 5 <= value <= 7 * 24 * 60:
        raise WorkflowError(f"{where}.schedule: minutes must be a whole number from 5 to 10080")
    since = raw.get("since", "declared")
    if since not in ("declared", "last_update"):
        raise WorkflowError(f"{where}.schedule.since must be declared or last_update")
    return Schedule(every_minutes=every, after_minutes=after, since=since)


@dataclass(frozen=True)
class Step:
    action: str
    params: dict
    name: str = ""
    continue_on_error: bool = False


@dataclass(frozen=True)
class Workflow:
    id: str
    name: str
    triggers: tuple[str, ...]
    steps: tuple[Step, ...]
    match: str = "all"
    rules: tuple[Rule, ...] = ()
    description: str = ""
    enabled: bool = True
    once_per_incident: bool = False  # skip if it already ran (and did not fail) on this incident
    source: str = ""
    schedule: "Schedule | None" = None


def _validate_step(raw, where: str, config: Config) -> Step:
    if not isinstance(raw, dict):
        raise WorkflowError(f"{where} must be a mapping with an action")
    raw = dict(raw)
    action = raw.pop("action", None)
    name = str(raw.pop("name", "") or "")
    continue_on_error = raw.pop("continue_on_error", False)
    if not isinstance(continue_on_error, bool):
        raise WorkflowError(f"{where}.continue_on_error must be true or false")
    spec = ACTIONS.get(action)
    if spec is None:
        raise WorkflowError(f"{where}: unknown action {action!r}; available: {sorted(ACTIONS)}")
    missing = [k for k in spec.required if k not in raw]
    unknown = sorted(set(raw) - set(spec.required) - set(spec.optional))
    if missing:
        raise WorkflowError(f"{where} ({action}): missing {missing}")
    if unknown:
        raise WorkflowError(f"{where} ({action}): unknown keys {unknown}")
    _check_templates(raw, where)

    if action == "slack.post_message":
        channel = raw.get("channel", "incident")
        if channel != "incident" and not _SLACK_CHANNEL.match(str(channel)):
            raise WorkflowError(f"{where}.channel must be 'incident' or a Slack channel ID (C...)")
    if action == "slack.invite" and not (raw.get("users") or raw.get("groups")):
        raise WorkflowError(f"{where} (slack.invite): list users and/or groups")
    for key in ("users", "groups"):
        if key in raw and not isinstance(raw[key], list):
            raise WorkflowError(f"{where}.{key} must be a list")
    if action == "incident.request_form":
        if config.form(str(raw["form"])) is None:
            raise WorkflowError(f"{where}: there is no form {raw['form']!r} (define it under forms:)")
        who = str(raw.get("assignee") or "")
        if who.startswith("role:") and who[5:] not in {r.slug for r in config.roles}:
            raise WorkflowError(f"{where}.assignee: unknown role {who[5:]!r}")
        hours = raw.get("due_in_hours")
        if hours is not None and (isinstance(hours, bool) or not isinstance(hours, (int, float)) or not 0 < hours <= 24 * 365):
            raise WorkflowError(f"{where}.due_in_hours must be a number of hours greater than 0")
    if action == "pagerduty.event":
        if not _ENV_NAME.match(str(raw["routing_key_env"])):
            raise WorkflowError(f"{where}.routing_key_env must name an environment variable")
        if raw.get("event_action", "trigger") not in ("trigger", "acknowledge", "resolve"):
            raise WorkflowError(f"{where}.event_action must be trigger, acknowledge or resolve")
        if raw.get("event_action", "trigger") == "trigger" and "summary" not in raw:
            raise WorkflowError(f"{where} (pagerduty.event): a trigger needs a summary")
    if action == "jira.create_issue":
        if not str(raw["base_url"]).startswith("https://"):
            raise WorkflowError(f"{where}.base_url must use https://, e.g. https://yourcompany.atlassian.net")
        for key in ("email_env", "token_env"):
            if not _ENV_NAME.match(str(raw[key])):
                raise WorkflowError(f"{where}.{key} must name an environment variable")
        if not re.fullmatch(r"[A-Z][A-Z0-9_]{0,9}", str(raw["project"])):
            raise WorkflowError(f"{where}.project must be a Jira project key such as SEC")
        if raw.get("save_to_field") and config.custom_field(raw["save_to_field"]) is None:
            raise WorkflowError(f"{where}: there is no custom field {raw['save_to_field']!r}")
    if action == "incident.attach_runbook" and config.runbook(str(raw["runbook"])) is None:
        raise WorkflowError(f"{where}: there is no runbook {raw['runbook']!r} (define it under runbooks:)")
    if action == "opsgenie.alert":
        if not _ENV_NAME.match(str(raw["api_key_env"])):
            raise WorkflowError(f"{where}.api_key_env must name an environment variable")
        alert_action = raw.get("alert_action", "create")
        if alert_action not in ("create", "acknowledge", "close"):
            raise WorkflowError(f"{where}.alert_action must be create, acknowledge or close")
        if alert_action == "create" and "message" not in raw:
            raise WorkflowError(f"{where} (opsgenie.alert): creating an alert needs a message")
        if raw.get("region", "us") not in OPSGENIE_URLS:
            raise WorkflowError(f"{where}.region must be us or eu")
        priority = str(raw.get("priority", "P3"))
        if "{{" not in priority and priority.upper() not in OPSGENIE_PRIORITIES:
            raise WorkflowError(f"{where}.priority must be one of {list(OPSGENIE_PRIORITIES)}")
        for key in ("tags", "responders"):
            if key in raw and not isinstance(raw[key], list):
                raise WorkflowError(f"{where}.{key} must be a list")
        for i, r in enumerate(raw.get("responders") or []):
            if not isinstance(r, dict) or r.get("type") not in OPSGENIE_RESPONDER_TYPES \
                    or not ({"name", "id", "username"} & set(r)) or set(r) - {"type", "name", "id", "username"}:
                raise WorkflowError(f"{where}.responders[{i}] must be {{type: team|user|escalation|schedule, "
                                    "name: ...}} (or id:, or username: for a user)")
    if action == "linear.create_issue":
        if not _ENV_NAME.match(str(raw["api_key_env"])):
            raise WorkflowError(f"{where}.api_key_env must name an environment variable")
        if not _UUID.match(str(raw["team_id"])):
            raise WorkflowError(f"{where}.team_id must be the Linear team's ID (a UUID: Linear, Cmd/Ctrl+K, "
                                "'Copy model UUID' on the team)")
        if raw.get("project_id") and not _UUID.match(str(raw["project_id"])):
            raise WorkflowError(f"{where}.project_id must be a Linear project ID (a UUID)")
        labels = raw.get("label_ids")
        if labels is not None and (not isinstance(labels, list) or not all(_UUID.match(str(x)) for x in labels)):
            raise WorkflowError(f"{where}.label_ids must be a list of Linear label IDs (UUIDs)")
        priority = raw.get("priority")
        if priority is not None and (isinstance(priority, bool) or priority not in (0, 1, 2, 3, 4)):
            raise WorkflowError(f"{where}.priority must be 0 (none), 1 (urgent), 2 (high), 3 (medium) or 4 (low)")
        if raw.get("save_to_field") and config.custom_field(raw["save_to_field"]) is None:
            raise WorkflowError(f"{where}: there is no custom field {raw['save_to_field']!r}")
    if action == "incident.add_task" and "due_in_hours" in raw:
        hours = raw["due_in_hours"]
        if isinstance(hours, bool) or not isinstance(hours, (int, float)) or not 0 < hours <= 24 * 365:
            raise WorkflowError(f"{where}.due_in_hours must be a number of hours greater than 0")
    if action == "incident.set_field" and config.custom_field(raw["field"]) is None:
        raise WorkflowError(f"{where}: there is no custom field {raw['field']!r}")
    if action == "incident.assign_role" and raw["role"] != "lead" and raw["role"] not in {r.slug for r in config.roles}:
        raise WorkflowError(f"{where}: unknown role {raw['role']!r}")
    if action == "http.request":
        url = str(raw["url"])
        if not (url.startswith("https://") or _LOCAL_HTTP.match(url) or url.startswith("{{")):
            raise WorkflowError(f"{where}.url must use https:// (plain http only for localhost)")
        if str(raw.get("method", "POST")).upper() not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            raise WorkflowError(f"{where}.method must be GET, POST, PUT, PATCH or DELETE")
        raw["method"] = str(raw.get("method", "POST")).upper()
        if "json" in raw and "body" in raw:
            raise WorkflowError(f"{where}: use json or body, not both")
        for header, env_name in (raw.get("headers_from_env") or {}).items():
            if not _ENV_NAME.match(str(env_name)):
                raise WorkflowError(f"{where}.headers_from_env.{header} must name an environment variable")
        timeout = raw.get("timeout", 10)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 1 <= timeout <= 30:
            raise WorkflowError(f"{where}.timeout must be 1-30 seconds")
    return Step(action, raw, name, continue_on_error)


def _validate_rule(raw, where: str, config: Config) -> Rule:
    if not isinstance(raw, dict) or "field" not in raw:
        raise WorkflowError(f"{where} must look like {{field: incident.severity, is: sev1}}")
    path = str(raw["field"])
    ops = [k for k in raw if k != "field"]
    if len(ops) != 1 or ops[0] not in OPERATORS:
        raise WorkflowError(f"{where}: use exactly one operator from {list(OPERATORS)}")
    op, value = ops[0], raw[ops[0]]
    if not (path.startswith("incident.") or path.startswith("event.")):
        raise WorkflowError(f"{where}.field must start with incident. or event.")
    if op == "is_set" and not isinstance(value, bool):
        raise WorkflowError(f"{where}: is_set takes true or false")
    if op in ("gt", "gte", "lt", "lte") and _number(value) is None:
        raise WorkflowError(f"{where}: {op} takes a number")
    known = {"incident.type": {t.slug for t in config.incident_types},
             "incident.severity": {s.slug for s in config.severities},
             "incident.status": {s.slug for s in config.statuses} | {"resolved"}}
    if path in known and op in ("is", "is_not"):
        # written as in the settings (data_breach) or as the slug (data-breach)
        values = [slugify(str(v)) for v in (value if isinstance(value, list) else [value])]
        bad = [v for v in values if v not in known[path]]
        if bad:
            raise WorkflowError(f"{where}: {bad} are not valid for {path}; use slugs from firstresponder.yaml")
        value = values if isinstance(value, list) else values[0]
    if path.startswith("incident.custom_fields."):
        slug = path.split(".", 2)[2]
        f = config.custom_field(slug)
        if f is None:
            raise WorkflowError(f"{where}: there is no custom field {slug!r}")
        if f.options and op in ("is", "is_not", "contains_any", "contains_all", "contains_none"):
            bad = [v for v in (value if isinstance(value, list) else [value]) if v not in f.options]
            if bad:
                raise WorkflowError(f"{where}: {bad} are not options of {slug}")
    return Rule(path, op, value)


def parse_workflow(raw, config: Config, source: str = "") -> Workflow:
    where = f"{source}: workflow" if source else "workflow"
    if not isinstance(raw, dict):
        raise WorkflowError(f"{where} must be a mapping")
    if True in raw or "on" in raw:
        raise WorkflowError(f"{where}: use 'triggers:' (YAML reads a bare 'on:' key as true)")
    unknown = set(raw) - {"id", "name", "description", "enabled", "once_per_incident", "triggers", "when", "steps",
                          "schedule"}
    if unknown:
        raise WorkflowError(f"{where}: unknown keys {sorted(unknown)}")
    if isinstance(raw.get("id"), bool):
        raise WorkflowError(f"{where}: put the id in quotes; YAML reads words like on/off/yes/no as true/false")
    wid = str(raw.get("id") or "")
    if not _ID.match(wid):
        raise WorkflowError(f"{where}: id must be 1-40 lowercase letters, numbers or hyphens")
    where = f"{source}: workflow {wid}" if source else f"workflow {wid}"
    triggers = raw.get("triggers")
    if not isinstance(triggers, list) or not triggers or any(t not in TRIGGERS for t in triggers):
        raise WorkflowError(f"{where}: triggers must list one or more of {list(TRIGGERS)}")

    when = raw.get("when") or {}
    if isinstance(when, list):
        when = {"match": "all", "rules": when}
    if not isinstance(when, dict) or set(when) - {"match", "rules"}:
        raise WorkflowError(f"{where}.when must have match and rules")
    match = when.get("match", "all")
    if match not in ("all", "any", "none"):
        raise WorkflowError(f"{where}.when.match must be all, any or none")
    rules_raw = when.get("rules") or []
    if not isinstance(rules_raw, list):
        raise WorkflowError(f"{where}.when.rules must be a list")
    rules = tuple(_validate_rule(r, f"{where}.when.rules[{i}]", config) for i, r in enumerate(rules_raw))

    steps_raw = raw.get("steps")
    if not isinstance(steps_raw, list) or not steps_raw:
        raise WorkflowError(f"{where}: steps must list at least one step")
    steps = tuple(_validate_step(s, f"{where}.steps[{i}]", config) for i, s in enumerate(steps_raw))
    enabled = raw.get("enabled", True)
    once = raw.get("once_per_incident", False)
    if not isinstance(enabled, bool) or not isinstance(once, bool):
        raise WorkflowError(f"{where}: enabled and once_per_incident must be true or false")
    schedule = None
    if SCHEDULE in triggers:
        schedule = _parse_schedule(raw.get("schedule"), where)
    elif "schedule" in raw:
        raise WorkflowError(f"{where}: schedule only applies with triggers: [schedule]")
    return Workflow(id=wid, name=str(raw.get("name") or wid), triggers=tuple(triggers), steps=steps, match=match,
                    rules=rules, description=str(raw.get("description") or ""), enabled=enabled,
                    once_per_incident=once, source=source, schedule=schedule)


def load_workflows(directory: Path, config: Config) -> tuple[Workflow, ...]:
    """Every workflow in *.yaml / *.yml under directory (a file may hold one
    workflow, a list of them, or several YAML documents)."""
    if not directory.is_dir():
        return ()
    out: list[Workflow] = []
    for path in sorted(list(directory.glob("*.yaml")) + list(directory.glob("*.yml"))):
        try:
            docs = list(yaml.safe_load_all(path.read_text(encoding="utf-8-sig")))
        except yaml.YAMLError as exc:
            raise WorkflowError(f"{path.name}: not valid YAML: {exc}") from None
        for doc in docs:
            if doc is None:
                continue
            for item in (doc if isinstance(doc, list) else [doc]):
                out.append(parse_workflow(item, config, path.name))
    seen: set[str] = set()
    for wf in out:
        if wf.id in seen:
            raise WorkflowError(f"two workflows have the id {wf.id!r}")
        seen.add(wf.id)
    return tuple(out)


# ---- engine ---------------------------------------------------------------------

class WorkflowEngine:
    def __init__(self, *, workflows, service, session=None, submit: Callable | None = None,
                 clock: Callable[[], datetime] | None = None, env=None):
        if session is None:
            import requests

            session = requests.Session()
        self.workflows = tuple(workflows)
        self.service = service
        self.repo = service.repo
        self.session = session
        self.env = os.environ if env is None else env
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        if submit is None:
            submit = ThreadPoolExecutor(max_workers=4, thread_name_prefix="workflow").submit
        self.submit = submit

    def get(self, workflow_id: str) -> Workflow | None:
        return next((w for w in self.workflows if w.id == workflow_id), None)

    def manual_workflows(self) -> list[Workflow]:
        return [w for w in self.workflows if w.enabled and MANUAL in w.triggers]

    @staticmethod
    def context(incident: dict | None, event: dict, wf: Workflow) -> dict:
        return {"incident": incident or {}, "event": event, "workflow": {"id": wf.id, "name": wf.name}}

    def on_event(self, payload: dict) -> None:
        """EventBus subscriber. Workflow-made changes never trigger workflows."""
        if str(payload.get("actor") or "").startswith(ACTOR_PREFIX) or not payload.get("incident"):
            return
        event = {"type": payload["type"], "actor": payload.get("actor"), "data": payload.get("data") or {}}
        for wf in self.workflows:
            if not wf.enabled or payload["type"] not in wf.triggers:
                continue
            ctx = self.context(payload["incident"], event, wf)
            if conditions_hold(wf.match, wf.rules, ctx) and not self._already_ran(wf, payload["incident"]["id"]):
                self.submit(self._run, wf, ctx, payload["type"], payload.get("id"), payload["incident"]["id"],
                            payload.get("actor"))

    def run_scheduled(self, wf: Workflow, incident_id: int) -> bool:
        """Called by the scheduler when a scheduled workflow is due. Runs inline
        (the scheduler has its own thread). True if it ran."""
        inc = self.repo.get(incident_id)
        if inc is None or not inc.is_open:
            return False
        incident = ev.incident_dict(inc, self.service.config, self.repo.roles(inc.id))
        ctx = self.context(incident, {"type": SCHEDULE, "actor": "scheduler", "data": {}}, wf)
        if not conditions_hold(wf.match, wf.rules, ctx) or self._already_ran(wf, inc.id):
            return False
        self._run(wf, ctx, SCHEDULE, None, inc.id, "scheduler")
        return True

    def _already_ran(self, wf: Workflow, incident_id: int) -> bool:
        if not wf.once_per_incident:
            return False
        return any(r.status != "failed" for r in self.repo.runs(incident_id=incident_id, workflow_id=wf.id, limit=20))

    def run_manual(self, workflow_id: str, incident_id: int, actor: str) -> str:
        wf = self.get(workflow_id)
        if wf is None or not wf.enabled or MANUAL not in wf.triggers:
            return f"There is no manual workflow called `{messages.escape(workflow_id)}`."
        inc = self.repo.get(incident_id)
        incident = ev.incident_dict(inc, self.service.config, self.repo.roles(inc.id))
        ctx = self.context(incident, {"type": MANUAL, "actor": actor, "data": {}}, wf)
        if not conditions_hold(wf.match, wf.rules, ctx):
            return f"*{messages.escape(wf.name)}* does not apply to this incident (its conditions are not met)."
        if self._already_ran(wf, inc.id):
            return f"*{messages.escape(wf.name)}* runs once per incident and has already run here."
        self.submit(self._run, wf, ctx, MANUAL, None, inc.id, actor)
        return f"Running *{messages.escape(wf.name)}*."

    def _run(self, wf: Workflow, ctx: dict, trigger: str, event_id, incident_id, triggered_by) -> int:
        """Run the steps in order. A failed step stops the run unless it has
        continue_on_error. Status: succeeded | partial (a step failed but the
        run went on) | failed."""
        run_id = self.repo.start_run(workflow_id=wf.id, trigger=trigger, event_id=event_id, incident_id=incident_id,
                                     actor=triggered_by, at=self.clock())
        # Each run gets its own scope, so concurrent runs never share an actor.
        scope = SimpleNamespace(service=self.service, session=self.session, env=self.env,
                                actor=ACTOR_PREFIX + wf.id)
        entries, failed, had_errors = [], False, False
        for i, step in enumerate(wf.steps):
            entry = {"step": i, "action": step.action, "name": step.name}
            try:
                entry["detail"] = ACTIONS[step.action].run(scope, ctx, step.params, incident_id)
                entry["status"] = "succeeded"
            except Exception as exc:
                reason = _slack_code(exc) if getattr(exc, "response", None) is not None else (str(exc) or type(exc).__name__)
                entry["status"], entry["error"] = "failed", reason[:500]
                log.warning("Workflow %s step %d (%s) failed: %s", wf.id, i, step.action, reason)
                entries.append(entry)
                if step.continue_on_error:
                    had_errors = True
                    continue
                failed = True
                break
            entries.append(entry)
        status = "failed" if failed else ("partial" if had_errors else "succeeded")
        self.repo.finish_run(run_id, status=status, steps=entries, at=self.clock())
        return run_id

    def dry_run(self, wf: Workflow, incident: dict, trigger: str, data: dict | None = None) -> dict:
        """What the workflow would do, without doing it: each rule's result and
        each step with its templates filled in."""
        ctx = self.context(incident, {"type": trigger, "actor": "dry-run", "data": data or {}}, wf)
        rules = [{"field": r.path, r.op: r.value, "value": lookup(ctx, r.path), "holds": check(r, ctx)}
                 for r in wf.rules]
        steps = []
        for step in wf.steps:
            env = SLACK_TEMPLATES if step.action.startswith("slack.") and "text" in step.params else PLAIN_TEMPLATES
            try:
                rendered = render(env, step.params, ctx)
            except Exception as exc:
                rendered = {"error": str(exc)}
            steps.append({"action": step.action, "params": rendered})
        return {"workflow": wf.id, "trigger_matches": trigger in wf.triggers,
                "conditions_hold": conditions_hold(wf.match, wf.rules, ctx), "rules": rules, "steps": steps}


def _slack_code(exc) -> str:
    try:
        return str(exc.response.get("error") or exc)
    except Exception:
        return str(exc)
