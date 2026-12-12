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

Runs are queued in the database when their trigger fires and executed by
worker threads, each recorded with a log of its steps. A restart resumes them;
temporary failures are retried (see WorkflowEngine). A step can set
retries: 0-5 (default 2); http.request can set safe_to_repeat: true when the
receiving end de-duplicates, so it is also retried after timeouts and 5xx. Changes made by a workflow are
attributed to "workflow:<id>" and never trigger other workflows, so
workflows cannot set each other off in loops.
"""

from __future__ import annotations

import json
import logging
import os
import random
import re
import secrets
import socket
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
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


class WorkflowError(ConfigError):
    pass


class StepError(Exception):
    """A step could not do its job; the message goes into the run log."""


class TransientError(StepError):
    """The service could not take the request right now (HTTP 429 or 5xx).

    refused: the service certainly did not carry it out (429: rate limited), so
    any action may try again. Otherwise (5xx) it may have, so only actions that
    are safe to repeat try again."""

    def __init__(self, message: str, *, refused: bool = False, retry_after: float | None = None):
        super().__init__(message)
        self.refused, self.retry_after = refused, retry_after


def _retry_after(resp) -> float | None:
    """Seconds from a Retry-After header (a number of seconds or an HTTP date), if any."""
    headers = getattr(resp, "headers", None) or {}
    value = headers.get("Retry-After") or headers.get("retry-after")
    if not value:
        return None
    try:
        return max(0.0, float(value))
    except (TypeError, ValueError):
        pass
    try:
        from email.utils import parsedate_to_datetime

        return max(0.0, (parsedate_to_datetime(str(value)) - datetime.now(timezone.utc)).total_seconds())
    except (TypeError, ValueError, IndexError):
        return None


def _check_status(resp, ok: tuple[int, ...], prefix: str = "") -> None:
    code = resp.status_code
    if code in ok:
        return
    if code == 429 or code >= 500:
        raise TransientError(f"{prefix}HTTP {code}", refused=code == 429, retry_after=_retry_after(resp))
    raise StepError(f"{prefix}HTTP {code}")


def failure_kind(exc: BaseException) -> tuple[str, float | None]:
    """How a step failed: "refused" (certainly not carried out; safe to retry),
    "transient" (temporary, but it may have happened), or "permanent"."""
    if isinstance(exc, TransientError):
        return ("refused" if exc.refused else "transient"), exc.retry_after
    if isinstance(exc, StepError):
        return "permanent", None
    response = getattr(exc, "response", None)
    if type(exc).__name__ == "SlackApiError" and response is not None:
        code = getattr(response, "status_code", 200)
        error = response.get("error") if hasattr(response, "get") else None
        if code == 429 or error == "ratelimited":
            return "refused", _retry_after(response)
        if code >= 500 or error in ("internal_error", "fatal_error", "service_unavailable", "request_timeout"):
            return "transient", None
        return "permanent", None
    try:
        import requests

        if isinstance(exc, requests.ConnectTimeout):
            return "refused", None       # never connected, so nothing was sent
        if isinstance(exc, (requests.ConnectionError, requests.Timeout)):
            return "transient", None
    except ImportError:  # pragma: no cover
        pass
    if isinstance(exc, (TimeoutError, ConnectionError)) or type(exc).__name__ in ("URLError", "RemoteDisconnected"):
        return "transient", None
    return "permanent", None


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
    # True when doing it twice has the same effect as once (a dedup key, an
    # "already attached" check, setting a value): it may be retried after a
    # timeout or 5xx, and repeated if FirstResponder stopped in the middle of it.
    repeat_safe: bool = False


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
    _check_status(resp, (200, 202), "PagerDuty answered ")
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
    _, session = _destination(engine, params, base) if params.get("connection") else (None, engine.session)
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
    resp = session.post(f"{base}/rest/api/3/issue", json={"fields": issue}, timeout=15,
                               allow_redirects=False, headers={"Authorization": f"Basic {auth}",
                                                               "Accept": "application/json",
                                                               "User-Agent": "FirstResponder-Workflows/1"})
    _check_status(resp, (201,), "Jira answered ")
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
    _check_status(resp, (202,), "Opsgenie answered ")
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
    _check_status(resp, (200,), "Linear answered ")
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


def _destination(engine, params, url: str):
    """The connection a step uses (if any) and the session to send with. The URL
    must stay under the connection's base; without one it must be https."""
    name = params.get("connection")
    if not name:
        if not url.startswith("https://"):
            raise StepError("url must use https://")
        return None, engine.session
    conn = engine.service.config.connection(name)
    if conn is None:
        raise StepError(f"there is no connection {name!r}")
    if not conn.covers(url):
        raise StepError(f"url {url!r} is not under connection {name} ({conn.url})")
    return conn, (engine.session_private if conn.allow_private_network else engine.session)


def _http(engine, ctx, params, incident_id):
    url = str(render(PLAIN_TEMPLATES, params["url"], ctx))
    conn, session = _destination(engine, params, url)
    headers = {"User-Agent": "FirstResponder-Workflows/1"}
    headers.update({k: str(v) for k, v in render(PLAIN_TEMPLATES, params.get("headers") or {}, ctx).items()})
    for header, env_name in (params.get("headers_from_env") or {}).items():
        if conn is None or env_name not in conn.secrets:   # also checked when the workflow loads
            raise StepError(f"{env_name} may only be sent through a connection that lists it")
        secret = engine.env.get(env_name)
        if not secret:
            raise StepError(f"environment variable {env_name} is not set")
        headers[header] = secret
    kwargs = {"headers": headers, "timeout": params.get("timeout", 10), "allow_redirects": False}
    if "json" in params:
        kwargs["json"] = render(PLAIN_TEMPLATES, params["json"], ctx)
    elif "body" in params:
        kwargs["data"] = str(render(PLAIN_TEMPLATES, params["body"], ctx)).encode()
    resp = session.request(params.get("method", "POST"), url, **kwargs)
    _check_status(resp, tuple(range(200, 300)))
    return f"HTTP {resp.status_code}"


ACTIONS: dict[str, Action] = {
    "slack.post_message": Action(("text",), ("channel",), _slack_message),
    "slack.dm": Action(("users", "text"), (), _slack_dm),
    "slack.invite": Action((), ("users", "groups"), _slack_invite, repeat_safe=True),
    "slack.add_bookmark": Action(("title", "url"), (), _slack_bookmark),
    "incident.add_note": Action(("text",), (), _add_note),
    "incident.set_field": Action(("field", "value"), (), _set_field, repeat_safe=True),
    "incident.assign_role": Action(("role", "user"), (), _assign_role, repeat_safe=True),
    "incident.add_task": Action(("title",), ("assignee", "due_in_hours"), _add_task),
    "incident.request_form": Action(("form",), ("assignee", "due_in_hours", "note"), _request_form),
    "incident.attach_runbook": Action(("runbook",), (), _attach_runbook, repeat_safe=True),
    "opsgenie.alert": Action(("api_key_env",), ("alert_action", "message", "alias", "priority", "description",
                                                "responders", "tags", "note", "region"), _opsgenie,
                             repeat_safe=True),   # the alias de-duplicates
    "linear.create_issue": Action(("api_key_env", "team_id", "title"),
                                  ("description", "priority", "label_ids", "project_id", "post_link",
                                   "save_to_field"), _linear),
    "pagerduty.event": Action(("routing_key_env",), ("summary", "severity", "event_action", "dedup_key", "source"),
                              _pagerduty, repeat_safe=True),   # the dedup key de-duplicates
    "jira.create_issue": Action(("base_url", "project", "summary", "email_env", "token_env"),
                                ("issue_type", "description", "labels", "post_link", "save_to_field", "connection"),
                                _jira),
    "http.request": Action(("url",), ("method", "headers", "headers_from_env", "json", "body", "timeout",
                                      "safe_to_repeat", "connection"), _http),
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
    retries: int | None = None   # None: DEFAULT_RETRIES


DEFAULT_RETRIES = 2              # so up to 3 attempts
MAX_RETRIES = 5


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
    retries = raw.pop("retries", None)
    if retries is not None and (isinstance(retries, bool) or not isinstance(retries, int)
                                or not 0 <= retries <= MAX_RETRIES):
        raise WorkflowError(f"{where}.retries must be a whole number from 0 to {MAX_RETRIES}")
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
    own = config.own_secrets()
    used = [str(v) for k, v in raw.items() if k.endswith("_env")]
    used += [str(v) for v in (raw.get("headers_from_env") or {}).values()]
    clash = sorted(set(used) & own)
    if clash:
        raise WorkflowError(f"{where}: {clash} hold FirstResponder's own credentials and can never be sent by a "
                            "workflow")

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
        base = str(raw["base_url"]).rstrip("/")
        for key in ("email_env", "token_env"):
            if not _ENV_NAME.match(str(raw[key])):
                raise WorkflowError(f"{where}.{key} must name an environment variable")
        if raw.get("connection"):
            conn = _connection_for(raw, where, config)
            if not conn.covers(base):
                raise WorkflowError(f"{where}.base_url must be under connection {conn.name} ({conn.url})")
            missing = [str(raw[k]) for k in ("email_env", "token_env") if str(raw[k]) not in conn.secrets]
            if missing:
                raise WorkflowError(f"{where}: connection {conn.name} does not list {missing} under secrets")
        elif not _ATLASSIAN.match(base):
            raise WorkflowError(f"{where}.base_url must be https://<your-site>.atlassian.net (Jira Cloud); for any "
                                "other address, add a connection that lists the Jira secrets and name it here")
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
        conn = _connection_for(raw, where, config) if raw.get("connection") else None
        if conn is not None:
            # Templates may fill in the path, never the host: the fixed part must sit under the base URL.
            fixed = url.split("{", 1)[0]
            if not (conn.covers(url) or fixed.startswith(conn.url.rstrip("/") + "/")):
                raise WorkflowError(f"{where}.url must start with connection {conn.name}'s url ({conn.url}/...)")
        elif not url.startswith("https://"):
            raise WorkflowError(f"{where}.url must be a fixed https:// address (plain http, or an address taken "
                                "from a template, needs a connection)")
        secrets_sent = [str(n) for n in (raw.get("headers_from_env") or {}).values()]
        if secrets_sent and conn is None:
            raise WorkflowError(f"{where}: headers_from_env sends secrets, so name a connection "
                                "(connections: in firstresponder.yaml) that lists them")
        not_listed = [n for n in secrets_sent if conn is not None and n not in conn.secrets]
        if not_listed:
            raise WorkflowError(f"{where}: connection {conn.name} does not list {not_listed} under secrets")
        if str(raw.get("method", "POST")).upper() not in ("GET", "POST", "PUT", "PATCH", "DELETE"):
            raise WorkflowError(f"{where}.method must be GET, POST, PUT, PATCH or DELETE")
        raw["method"] = str(raw.get("method", "POST")).upper()
        if "json" in raw and "body" in raw:
            raise WorkflowError(f"{where}: use json or body, not both")
        for header, env_name in (raw.get("headers_from_env") or {}).items():
            if not _ENV_NAME.match(str(env_name)):
                raise WorkflowError(f"{where}.headers_from_env.{header} must name an environment variable")
        if not isinstance(raw.get("safe_to_repeat", False), bool):
            raise WorkflowError(f"{where}.safe_to_repeat must be true or false")
        timeout = raw.get("timeout", 10)
        if isinstance(timeout, bool) or not isinstance(timeout, (int, float)) or not 1 <= timeout <= 30:
            raise WorkflowError(f"{where}.timeout must be 1-30 seconds")
    return Step(action, raw, name, continue_on_error, retries)


_ATLASSIAN = re.compile(r"^https://[a-z0-9][a-z0-9-]*\.atlassian\.net$")


def _connection_for(raw, where: str, config: Config):
    conn = config.connection(str(raw["connection"]))
    if conn is None:
        names = [c.name for c in config.connections]
        raise WorkflowError(f"{where}: there is no connection {raw['connection']!r} "
                            f"(define it under connections:; defined: {names or 'none'})")
    return conn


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

LEASE = timedelta(minutes=5)          # a worker must check in within this, or the run is recovered
STALE_EVENTS = timedelta(hours=6)     # undispatched events older than this are not run after an outage
BACKOFF = (10, 60, 300, 900, 900)     # seconds before retry 1, 2, 3...
MAX_WAIT = 900                        # cap on a Retry-After the service asks for
MAINTENANCE_EVERY = 15.0              # seconds between lease recovery / dispatch sweeps


def _jsonable(value):
    return json.loads(json.dumps(value, default=str))


def _definition(wf: Workflow) -> dict:
    """What a run executes: pinned when it is queued, so editing the workflow
    later never changes a run that already started."""
    return {"name": wf.name, "once_per_incident": wf.once_per_incident,
            "steps": [{"action": st.action, "name": st.name, "params": _jsonable(st.params),
                       "continue_on_error": st.continue_on_error, "retries": st.retries} for st in wf.steps]}


# Actions that reach outside Slack and FirstResponder (paging, tickets, any URL):
# skipped on practice incidents, so a drill never pages anyone or opens a ticket.
OUTSIDE_ACTIONS = frozenset({"pagerduty.event", "opsgenie.alert", "jira.create_issue", "linear.create_issue",
                             "http.request"})


def repeat_safe(step: dict) -> bool:
    spec = ACTIONS.get(step.get("action"))
    if spec is None:
        return False
    return spec.repeat_safe or bool(step.get("action") == "http.request"
                                    and (step.get("params") or {}).get("safe_to_repeat"))


class WorkflowEngine:
    """Matches events to workflows and runs them, durably.

    A matching event becomes a queued run in the database, in the same
    transaction that marks the event dispatched (events a crash left
    undispatched are picked up again). Worker threads claim queued runs with a
    lease and record every step as it goes, so a restart resumes a run where it
    stopped instead of losing it or repeating finished steps.

    - A step that fails with a temporary error is retried with backoff:
      rate limits (HTTP 429) for any action; 5xx errors and timeouts only for
      actions that are safe to repeat (repeat_safe).
    - A step interrupted by a stop is repeated if it is safe to repeat;
      otherwise the run waits for a person (needs_attention): retry the step,
      skip it, or stop the run.
    - once_per_incident is enforced by a unique key, so two events at the same
      moment cannot both run it.

    submit(fn, run_id) is how new work is started: by default it wakes the
    workers; tests pass lambda fn, *a: fn(*a) to run inline."""

    def __init__(self, *, workflows, service, session=None, submit: Callable | None = None,
                 clock: Callable[[], datetime] | None = None, env=None, workers: int = 4,
                 jitter: Callable[[], float] | None = None):
        from .outbound import guarded_session

        # Public internet only; connections with allow_private_network use session_private.
        self.session = session if session is not None else guarded_session()
        self.session_private = session if session is not None else guarded_session(allow_private_network=True)
        self.workflows = tuple(workflows)
        self.service = service
        self.repo = service.repo
        self.env = os.environ if env is None else env
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.jitter = jitter or (lambda: random.uniform(0.8, 1.2))
        self.workers = workers
        self.instance = f"{socket.gethostname()[:30]}:{os.getpid()}:{secrets.token_hex(3)}"
        self._wake = threading.Event()
        self._stop = threading.Event()
        self._maintenance = threading.Lock()
        self._last_maintenance = 0.0
        self._threads: list[threading.Thread] = []
        self.submit = submit if submit is not None else (lambda fn, *a: self._wake.set())

    def get(self, workflow_id: str) -> Workflow | None:
        return next((w for w in self.workflows if w.id == workflow_id), None)

    def manual_workflows(self) -> list[Workflow]:
        return [w for w in self.workflows if w.enabled and MANUAL in w.triggers]

    @staticmethod
    def context(incident: dict | None, event: dict, wf: Workflow) -> dict:
        return {"incident": incident or {}, "event": event, "workflow": {"id": wf.id, "name": wf.name}}

    # ---- queueing ------------------------------------------------------------------------------

    def _run_row(self, wf: Workflow, ctx: dict, trigger: str, incident_id, actor) -> dict:
        return {"workflow_id": wf.id, "trigger": trigger, "incident_id": incident_id, "actor": actor,
                "started_at": self.clock(), "definition": _definition(wf), "context": _jsonable(ctx),
                "once_key": f"{wf.id}:{incident_id}" if wf.once_per_incident and incident_id else None}

    def _queue(self, rows: list[dict], event_id=None) -> list[int]:
        created = self.repo.enqueue_runs(rows, event_id=event_id, at=self.clock())
        for run_id in created:
            self.submit(self._process, run_id)
        return created

    def on_event(self, payload: dict) -> None:
        """EventBus subscriber (also used to re-dispatch events after a crash).
        Workflow-made changes never trigger workflows."""
        rows = []
        incident = payload.get("incident")
        if incident and not str(payload.get("actor") or "").startswith(ACTOR_PREFIX):
            event = {"type": payload["type"], "actor": payload.get("actor"), "data": payload.get("data") or {}}
            for wf in self.workflows:
                if not wf.enabled or payload["type"] not in wf.triggers:
                    continue
                ctx = self.context(incident, event, wf)
                if conditions_hold(wf.match, wf.rules, ctx) and not self._already_ran(wf, incident["id"]):
                    rows.append(self._run_row(wf, ctx, payload["type"], incident["id"], payload.get("actor")))
        if payload.get("id") is not None or rows:
            self._queue(rows, payload.get("id"))

    def dispatch_pending(self) -> int:
        """Queue runs for events that were stored but never dispatched (the
        process stopped in between). Events older than STALE_EVENTS are marked
        handled without running anything."""
        now = self.clock()
        skipped = self.repo.skip_stale_events(now - STALE_EVENTS, now)
        if skipped:
            log.warning("Skipped workflows for %d event(s) older than %s that were never dispatched",
                        skipped, STALE_EVENTS)
        count = 0
        for event in self.repo.undispatched_events(now - STALE_EVENTS):
            self.on_event(ev.payload_from_stored(event))
            count += 1
        return count

    def run_scheduled(self, wf: Workflow, incident_id: int) -> bool:
        """Called by the scheduler when a scheduled workflow is due. Queues a run; True if it did."""
        inc = self.repo.get(incident_id)
        if inc is None or not inc.is_open:
            return False
        incident = ev.incident_dict(inc, self.service.config, self.repo.roles(inc.id))
        ctx = self.context(incident, {"type": SCHEDULE, "actor": "scheduler", "data": {}}, wf)
        if not conditions_hold(wf.match, wf.rules, ctx) or self._already_ran(wf, inc.id):
            return False
        return bool(self._queue([self._run_row(wf, ctx, SCHEDULE, inc.id, "scheduler")]))

    def _already_ran(self, wf: Workflow, incident_id: int) -> bool:
        if not wf.once_per_incident:
            return False
        return any(r.status not in ("failed", "cancelled")
                   for r in self.repo.runs(incident_id=incident_id, workflow_id=wf.id, limit=20))

    def run_manual(self, workflow_id: str, incident_id: int, actor: str) -> str:
        wf = self.get(workflow_id)
        if wf is None or not wf.enabled or MANUAL not in wf.triggers:
            return f"There is no manual workflow called `{messages.escape(workflow_id)}`."
        inc = self.repo.get(incident_id)
        incident = ev.incident_dict(inc, self.service.config, self.repo.roles(inc.id))
        ctx = self.context(incident, {"type": MANUAL, "actor": actor, "data": {}}, wf)
        if not conditions_hold(wf.match, wf.rules, ctx):
            return f"*{messages.escape(wf.name)}* does not apply to this incident (its conditions are not met)."
        if self._already_ran(wf, inc.id) or not self._queue([self._run_row(wf, ctx, MANUAL, inc.id, actor)]):
            return f"*{messages.escape(wf.name)}* runs once per incident and has already run here."
        return f"Running *{messages.escape(wf.name)}*."

    # ---- executing -----------------------------------------------------------------------------

    def _process(self, run_id: int) -> bool:
        """Claim a queued run and execute it. False if another worker has it, or it is not due."""
        owner = f"{self.instance}:{secrets.token_hex(4)}"
        now = self.clock()
        if not self.repo.claim_run(run_id, owner, now=now, lease_until=now + LEASE):
            return False
        try:
            self._execute(run_id, owner)
        except Exception:
            # A bug, or the database went away: leave the lease to expire, and recovery takes it from there.
            log.exception("Workflow run %s stopped unexpectedly", run_id)
        return True

    def _execute(self, run_id: int, owner: str) -> None:
        run = self.repo.get_run(run_id)
        steps = (run.definition or {}).get("steps") or []
        ctx = run.context or {}
        entries = [dict(e) for e in (run.steps or [])]
        # Each run gets its own scope, so concurrent runs never share an actor.
        scope = SimpleNamespace(service=self.service, session=self.session, session_private=self.session_private,
                                env=self.env, actor=ACTOR_PREFIX + run.workflow_id)
        i, failed = run.next_step, False
        # A retry or a resume after a stop happens later than the event that queued the run.
        # If the incident was open then and is resolved now, carrying on could page someone
        # or open a ticket for an incident that is over: cancel instead. (Runs that a
        # resolve itself started, e.g. closing the alert, were queued with it resolved.)
        if run.steps and run.incident_id and not (ctx.get("incident") or {}).get("resolved_at"):
            inc = self.repo.get(run.incident_id)
            if inc is not None and not inc.is_open:
                self._cancel_running(run_id, owner, entries, i, steps,
                                     "the incident was resolved before this run could finish")
                return
        while i < len(steps):
            if self._stop.is_set():  # shutting down: hand the run back, it resumes at this step
                self.repo.save_run(run_id, owner, status="queued", steps=entries, next_step=i,
                                   available_at=None, lease_owner=None, lease_until=None)
                return
            current = self.get(run.workflow_id)
            if current is None or not current.enabled:
                self._cancel_running(run_id, owner, entries, i, steps, "the workflow was switched off or removed")
                return
            step = steps[i]
            entry = entries[i] if i < len(entries) else {"step": i, "action": step["action"],
                                                         "name": step.get("name", "")}
            entry["attempts"] = int(entry.get("attempts", 0)) + 1
            entry["status"] = "running"
            for stale in ("error", "retry_at"):
                entry.pop(stale, None)
            entries[i:i + 1] = [entry]
            now = self.clock()
            # Checkpoint before acting: if the process stops now, recovery knows this step was in flight.
            if not self.repo.save_run(run_id, owner, steps=entries, next_step=i, lease_until=now + LEASE):
                log.warning("Workflow run %s: lost its lease before step %d; another worker took over", run_id, i)
                return
            try:
                spec = ACTIONS.get(step["action"])
                if spec is None:
                    raise StepError(f"unknown action {step['action']!r}")
                if step["action"] in OUTSIDE_ACTIONS and (ctx.get("incident") or {}).get("drill"):
                    entry["status"], entry["detail"] = "skipped", "practice incident: nothing was sent"
                else:
                    entry["detail"] = spec.run(scope, ctx, step.get("params") or {}, run.incident_id)
                    entry["status"] = "succeeded"
            except Exception as exc:
                kind, retry_after = failure_kind(exc)
                reason = _slack_code(exc) if getattr(exc, "response", None) is not None else (str(exc) or type(exc).__name__)
                entry["error"] = reason[:500]
                log.warning("Workflow %s step %d (%s) failed: %s", run.workflow_id, i, step["action"], reason)
                retries = step.get("retries")
                retries = DEFAULT_RETRIES if retries is None else retries
                if (kind == "refused" or (kind == "transient" and repeat_safe(step))) and entry["attempts"] <= retries:
                    delay = BACKOFF[min(entry["attempts"] - 1, len(BACKOFF) - 1)] * self.jitter()
                    delay = max(delay, min(retry_after or 0, MAX_WAIT))
                    when = self.clock() + timedelta(seconds=delay)
                    entry["status"], entry["retry_at"] = "retrying", when.isoformat()
                    self.repo.save_run(run_id, owner, status="queued", steps=entries, next_step=i, available_at=when,
                                       lease_owner=None, lease_until=None)
                    return
                entry["status"] = "failed"
                if not step.get("continue_on_error"):
                    failed = True
                    break
            i += 1
            if not self.repo.save_run(run_id, owner, steps=entries, next_step=i, lease_until=self.clock() + LEASE):
                return
        self._finish(run_id, owner, entries, i, failed)

    @staticmethod
    def _mark_cancelled(entries: list, i: int, steps: list, reason: str) -> list:
        entries = [dict(e) for e in entries]
        entry = entries[i] if i < len(entries) else {"step": i, "action": steps[i]["action"] if i < len(steps) else "",
                                                     "name": (steps[i].get("name", "") if i < len(steps) else "")}
        entry["status"], entry["error"] = "cancelled", reason
        entry.pop("retry_at", None)
        entries[i:i + 1] = [entry]
        return entries

    def _cancel_running(self, run_id, owner, entries, i, steps, reason: str) -> None:
        log.info("Workflow run %s cancelled: %s", run_id, reason)
        self.repo.save_run(run_id, owner, status="cancelled", steps=self._mark_cancelled(entries, i, steps, reason),
                           next_step=i, finished_at=self.clock(), lease_owner=None, lease_until=None,
                           available_at=None, once_key=None)

    def cancel(self, run_id: int, actor: str, reason: str | None = None) -> bool:
        """Cancel a run that is waiting: queued (including waiting to retry) or needing
        attention. A run in the middle of a step cannot be stopped. True if cancelled."""
        run = self.repo.get_run(run_id)
        if run is None or run.status not in ("queued", "needs_attention"):
            return False
        steps = (run.definition or {}).get("steps") or []
        entries = self._mark_cancelled(run.steps or [], run.next_step, steps, reason or f"cancelled by {actor}")
        return self.repo.update_run_if(run_id, where_status=run.status, status="cancelled", steps=entries,
                                       finished_at=self.clock(), available_at=None, once_key=None)

    def cancel_switched_off(self) -> int:
        """Cancel waiting runs of workflows that were switched off or removed."""
        live = {w.id for w in self.workflows if w.enabled}
        count = 0
        for run in self.repo.runs_with_status(("queued", "needs_attention")):
            if run.workflow_id not in live and self.cancel(run.id, "FirstResponder",
                                                           "the workflow was switched off or removed"):
                count += 1
        return count

    def _finish(self, run_id: int, owner: str, entries: list, next_step: int, failed: bool) -> None:
        had_errors = any(e.get("status") == "failed" for e in entries)
        status = "failed" if failed else ("partial" if had_errors else "succeeded")
        values = {"status": status, "steps": entries, "next_step": next_step, "finished_at": self.clock(),
                  "lease_owner": None, "lease_until": None, "available_at": None}
        if failed:
            values["once_key"] = None  # a failed run does not count: the workflow may run again
        self.repo.save_run(run_id, owner, **values)

    def run_due(self, limit: int = 10) -> int:
        """Execute queued runs that are due (retries whose backoff has passed). Returns how many ran."""
        return sum(1 for run_id in self.repo.due_run_ids(self.clock(), limit) if self._process(run_id))

    # ---- recovery ------------------------------------------------------------------------------

    def recover(self) -> int:
        """Take back runs whose worker stopped checking in (the process died or
        hung). A step that was in flight is repeated if it is safe to repeat;
        otherwise the run waits for a person. Returns how many were recovered."""
        count = 0
        for run in self.repo.expired_runs(self.clock()):
            entries = [dict(e) for e in (run.steps or [])]
            steps = (run.definition or {}).get("steps") or []
            i = run.next_step
            in_flight = i < len(entries) and entries[i].get("status") == "running"
            safe = in_flight and i < len(steps) and repeat_safe(steps[i])
            if safe:
                limit = steps[i].get("retries")
                limit = 1 + (DEFAULT_RETRIES if limit is None else limit)
                if int(entries[i].get("attempts", 1)) >= limit:
                    # Interrupted on every attempt: perhaps the step itself brings the process down.
                    # Stop repeating it and let a person decide.
                    safe = False
            if in_flight and not safe:
                entries[i]["status"] = "unknown"
                entries[i]["error"] = ("FirstResponder stopped while this step was running, so it may or may not "
                                       "have happened. Check, then retry or skip it.")
                if int(entries[i].get("attempts", 1)) > 1 and i < len(steps) and repeat_safe(steps[i]):
                    entries[i]["error"] = (f"FirstResponder stopped during this step on all {entries[i]['attempts']} "
                                           "attempts, so it is no longer repeated on its own. Retry, skip or stop it.")
                if self.repo.update_run_if(run.id, where_status="running", where_owner=run.lease_owner,
                                           status="needs_attention", steps=entries, lease_owner=None,
                                           lease_until=None):
                    count += 1
                    self._flag(run, entries[i])
                continue
            if in_flight:
                entries[i]["status"] = "retrying"
                entries[i]["error"] = "FirstResponder stopped during this step; repeating it (it is safe to repeat)."
            if self.repo.update_run_if(run.id, where_status="running", where_owner=run.lease_owner, status="queued",
                                       steps=entries, available_at=None, lease_owner=None, lease_until=None):
                count += 1
                self.submit(self._process, run.id)
        return count

    def _flag(self, run, entry: dict) -> None:
        """Tell the incident that a run needs a decision (best effort)."""
        if not run.incident_id:
            return
        name = (run.definition or {}).get("name") or run.workflow_id
        text = (f"Workflow \"{name}\" needs attention: step {entry.get('step', 0) + 1} ({entry.get('action')}) was "
                "interrupted and may or may not have happened. Retry it, skip it or stop the run under "
                "Workflow runs in the web UI.")
        try:
            self.repo.add_event(run.incident_id, "error", ACTOR_PREFIX + run.workflow_id, text, self.clock())
            inc = self.repo.get(run.incident_id)
            if inc is not None and inc.channel_id:
                self.service.slack.chat_postMessage(channel=inc.channel_id, text=f":warning: {messages.escape(text)}")
        except Exception:
            log.exception("Could not report workflow run %s needing attention", run.id)

    def resolve(self, run_id: int, decision: str, actor: str) -> str:
        """A person's decision on a run that needs attention: retry the
        interrupted step, skip it (treat it as done) and go on, or stop the run."""
        if decision not in ("retry", "skip", "stop"):
            raise ValueError("decision must be retry, skip or stop")
        run = self.repo.get_run(run_id)
        if run is None or run.status != "needs_attention":
            raise ValueError("This run is not waiting for a decision.")
        entries = [dict(e) for e in (run.steps or [])]
        i = run.next_step
        entry = entries[i] if i < len(entries) else {"step": i}
        entry["decision"] = f"{decision} by {actor}"
        entries[i:i + 1] = [entry]
        if decision == "stop":
            entry["status"] = "failed"
            ok = self.repo.update_run_if(run_id, where_status="needs_attention", status="failed", steps=entries,
                                         finished_at=self.clock(), once_key=None)
            return "Stopped the run." if ok else "The run changed in the meantime; reload and try again."
        if decision == "retry":
            entry["status"], next_step = "retrying", i
        else:
            entry["status"], next_step = "skipped", i + 1
        entry.pop("error", None)
        ok = self.repo.update_run_if(run_id, where_status="needs_attention", status="queued", steps=entries,
                                     next_step=next_step, available_at=None)
        if not ok:
            return "The run changed in the meantime; reload and try again."
        self.submit(self._process, run_id)
        return "Retrying the step." if decision == "retry" else "Skipped the step; the run goes on."

    # ---- worker threads ------------------------------------------------------------------------

    def maintenance(self) -> None:
        """Recover expired leases and dispatch events a crash left behind."""
        if not self._maintenance.acquire(blocking=False):
            return
        try:
            self.recover()
            self.cancel_switched_off()
            self.dispatch_pending()
        except Exception:
            log.exception("Workflow maintenance failed")
        finally:
            self._last_maintenance = time.monotonic()
            self._maintenance.release()

    def _work(self) -> None:
        while not self._stop.is_set():
            if time.monotonic() - self._last_maintenance >= MAINTENANCE_EVERY:
                self.maintenance()
            try:
                ran = self.run_due(limit=1)
            except Exception:
                log.exception("Workflow worker failed")
                ran = 0
            if not ran:
                self._wake.wait(1.0)
                self._wake.clear()

    def start(self) -> None:
        self._stop.clear()
        self.maintenance()
        for n in range(self.workers):
            thread = threading.Thread(target=self._work, name=f"workflow-{n}", daemon=True)
            thread.start()
            self._threads.append(thread)

    def stop(self, timeout: float = 15.0) -> None:
        """Stop taking runs; runs in progress finish their current step and are handed back."""
        self._stop.set()
        self._wake.set()
        for thread in self._threads:
            thread.join(timeout)
        self._threads = []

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
