"""REST API, version 1. Every route except /healthz needs an API key:

    Authorization: Bearer fr_...

Read-only keys can call the GET routes; keys created with --write can also
declare, update, add notes, assign roles and resolve. Interactive docs are
served at /docs while the API is running."""

from __future__ import annotations

import json
import re
from datetime import datetime, timezone
from typing import Any, Callable, Literal

from fastapi import Depends, FastAPI, HTTPException, Query, Request
from fastapi.responses import PlainTextResponse
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer
from pydantic import BaseModel, Field

from . import __version__, fields
from .apikeys import verify_key
from .events import incident_dict, payload_from_stored
from .forms import Declaration, Update
from .service import IncidentError, IncidentService, task_dict

_SLACK_USER = re.compile(r"^[UW][A-Z0-9]{2,}$")


class DeclareIn(BaseModel):
    name: str = Field(min_length=1, max_length=100)
    summary: str = Field("", max_length=2000)
    type: str
    severity: str
    current_status: str = Field("", max_length=2000)
    next_steps: str = Field("", max_length=2000)
    next_update_at: datetime
    lead: str = Field(description="Slack user ID of the person who will lead the incident, e.g. U0123ABCD")
    private: bool = Field(False, description="Keep it off the dashboard, announcements and webhooks")
    drill: bool = Field(False, description="A practice incident: no paging or tickets, not in the metrics")
    custom_fields: dict[str, Any] = Field(default_factory=dict, description="slug -> value; see GET /api/v1/config")


class UpdateIn(BaseModel):
    status: str | None = None
    severity: str | None = None
    current_status: str | None = Field(None, max_length=2000)
    next_steps: str | None = Field(None, max_length=2000)
    next_update_at: datetime
    custom_fields: dict[str, Any] = Field(default_factory=dict,
                                          description="Fields to change; null clears one. Others keep their values.")


class NoteIn(BaseModel):
    text: str = Field(min_length=1, max_length=4000)


class ResolveIn(BaseModel):
    resolution: str = Field("", max_length=4000)
    custom_fields: dict[str, Any] = Field(default_factory=dict)


class TaskIn(BaseModel):
    title: str = Field(min_length=1, max_length=300)
    assignee: str | None = Field(None, description="Slack user ID")
    due_at: datetime | None = None


class FormIn(BaseModel):
    answers: dict[str, Any] = Field(description="custom field slug -> value, for this form's fields")


class TaskPatch(BaseModel):
    done: bool


class RunDecisionIn(BaseModel):
    decision: str = Field(pattern="^(retry|skip|stop)$")


class RolesIn(BaseModel):
    lead: str | None = None
    roles: dict[str, str | None] = Field(default_factory=dict)


def _aware(value: datetime) -> datetime:
    return value if value.tzinfo else value.replace(tzinfo=timezone.utc)


def create_api(*, service: IncidentService, clock: Callable[[], datetime] | None = None, engine=None,
               app: FastAPI | None = None, audit=None) -> FastAPI:
    """Settings are read from service.config on every request, so changes
    saved in the web UI apply to the API at once."""
    repo = service.repo
    clock = clock or (lambda: datetime.now(timezone.utc))
    app = app or FastAPI(title="FirstResponder API", version=__version__)

    class _Live:
        def __getattr__(self, name):
            return getattr(service.config, name)

    config = _Live()
    if audit is None:
        from .audit import NullAudit

        audit = NullAudit()
    from .alerts import AlertError, AlertIntake

    intake = AlertIntake(service, clock=clock)
    bearer = HTTPBearer(auto_error=False)

    def require(write: bool):
        def check(request: Request, creds: HTTPAuthorizationCredentials | None = Depends(bearer)):
            key = verify_key(repo, creds.credentials if creds else None, now=clock())
            ip = request.client.host if request.client else ""
            what = f"api.{request.method.lower()}"
            if key is None:
                audit.record("api:unknown", what, request.url.path, ip=ip, outcome="denied")
                raise HTTPException(401, "Missing, invalid or revoked API key",
                                    headers={"WWW-Authenticate": "Bearer"})
            if write and not key.can_write:
                audit.record(f"api:{key.name}", what, request.url.path, ip=ip, outcome="denied")
                raise HTTPException(403, "This API key is read-only")
            audit.record(f"api:{key.name}", what, request.url.path, ip=ip)
            return key
        return check

    reader, writer = require(False), require(True)

    def actor(key) -> str:
        return f"api:{key.name}"

    def visible(inc, key) -> bool:
        return inc is not None and (not inc.is_private or key.can_read_private)

    def load(incident_id: int, key):
        inc = repo.get(incident_id)
        if not visible(inc, key):  # private incidents do not exist for keys without private access
            raise HTTPException(404, "No such incident")
        return inc

    def show(inc) -> dict:
        return incident_dict(inc, service.config, repo.roles(inc.id))

    def check_slug(kind: str, value: str | None, lookup) -> None:
        if value is not None and lookup(value) is None:
            raise HTTPException(422, f"Unknown {kind} {value!r}; see GET /api/v1/config")

    def check_user(value: str | None, field: str) -> None:
        if value is not None and not _SLACK_USER.match(value):
            raise HTTPException(422, f"{field} must be a Slack user ID such as U0123ABCD")

    def check_fields(form: str, type_slug: str, severity_slug: str, submitted: dict, current: dict | None):
        changes, errors = fields.validate(config.custom_fields, form, type_slug, severity_slug, submitted, current)
        if errors:
            raise HTTPException(422, {"custom_fields": errors})
        return changes

    def run(fn):
        try:
            return fn()
        except IncidentError as exc:
            raise HTTPException(409, str(exc))

    @app.get("/healthz", include_in_schema=False)
    def healthz():
        return {"ok": True}

    @app.get("/api/v1/config")
    def get_config(key=Depends(reader)):
        def choices(items):
            return [{"slug": c.slug, "name": c.name} for c in items]
        return {
            "managed_by": {"source": service.config.managed_by.source,
                           "repository": service.config.managed_by.repository},
            "incident_types": [{"slug": t.slug, "name": t.name} for t in config.incident_types],
            "severities": choices(config.severities),
            "statuses": choices(config.statuses),
            "roles": [{"slug": "lead", "name": "Incident Lead"}] + choices(config.roles),
            "custom_fields": [
                {"slug": f.slug, "name": f.name, "type": f.type, "forms": list(f.forms),
                 "required_on": list(f.required_on), "options": list(f.options) or None,
                 "description": f.description or None,
                 "show_when": {"incident_types": list(f.incident_types), "severities": list(f.severities)}
                 if f.conditional else None}
                for f in config.custom_fields
            ],
        }

    @app.get("/api/v1/incidents")
    def list_incidents(state: Literal["open", "resolved", "all"] = "all", limit: int = Query(50, ge=1, le=200),
                       before_id: int | None = None, key=Depends(reader)):
        rows = repo.list_incidents(state=state, limit=limit, before_id=before_id)
        return {"incidents": [show(r) for r in rows if visible(r, key)],
                "next_before_id": rows[-1].id if len(rows) == limit else None}

    @app.get("/api/v1/incidents/{incident_id}")
    def get_incident(incident_id: int, key=Depends(reader)):
        return {"incident": show(load(incident_id, key))}

    @app.get("/api/v1/incidents/{incident_id}/timeline")
    def get_timeline(incident_id: int, key=Depends(reader)):
        load(incident_id, key)
        return {"timeline": [{"at": e.at.isoformat(), "kind": e.kind, "actor": e.actor, "text": e.text}
                             for e in repo.events(incident_id)]}

    @app.get("/api/v1/events")
    def list_events(after: int = 0, limit: int = Query(100, ge=1, le=500), incident_id: int | None = None,
                    key=Depends(reader)):
        rows = repo.events_after(after, limit, incident_id)
        out = [payload_from_stored(e) for e in rows]
        if not key.can_read_private:
            out = [e for e in out if not (e.get("incident") or {}).get("private")]
        return {"events": out, "next_after": rows[-1].id if rows else after}

    @app.get("/api/v1/workflows")
    def list_workflows(key=Depends(reader)):
        return {"workflows": [
            {"id": w.id, "name": w.name, "description": w.description or None, "enabled": w.enabled,
             "triggers": list(w.triggers), "steps": [s.action for s in w.steps], "source": w.source}
            for w in (engine.workflows if engine else ())
        ]}

    @app.get("/api/v1/workflow_runs")
    def list_runs(incident_id: int | None = None, workflow_id: str | None = None,
                  limit: int = Query(50, ge=1, le=200), key=Depends(reader)):
        rows = [r for r in repo.runs(incident_id=incident_id, workflow_id=workflow_id, limit=limit)
                if r.incident_id is None or visible(repo.get(r.incident_id), key)]
        return {"runs": [run_dict(r) for r in rows]}

    def run_dict(r) -> dict:
        def iso(dt):
            return dt.isoformat() if dt else None

        return {"id": r.id, "workflow_id": r.workflow_id, "trigger": r.trigger, "event_id": r.event_id,
                "incident_id": r.incident_id, "triggered_by": r.actor, "status": r.status, "steps": r.steps,
                "next_step": r.next_step, "next_attempt_at": iso(r.available_at) if r.status == "queued" else None,
                "started_at": iso(r.started_at), "finished_at": iso(r.finished_at)}

    def load_run(run_id: int, key):
        r = repo.get_run(run_id)
        if r is None or (r.incident_id is not None and not visible(repo.get(r.incident_id), key)):
            raise HTTPException(404, "No such workflow run")
        return r

    @app.get("/api/v1/workflow_runs/{run_id}")
    def get_run(run_id: int, key=Depends(reader)):
        return {"run": run_dict(load_run(run_id, key))}

    @app.post("/api/v1/workflow_runs/{run_id}/cancel")
    def cancel_run(run_id: int, key=Depends(writer)):
        """Cancel a waiting run (queued, waiting to retry, or needing attention)."""
        load_run(run_id, key)
        if engine is None:
            raise HTTPException(503, "Workflows are not running")
        if not engine.cancel(run_id, actor(key)):
            raise HTTPException(409, "Only a waiting run can be cancelled")
        return {"run": run_dict(repo.get_run(run_id))}

    @app.post("/api/v1/workflow_runs/{run_id}/resolve")
    def resolve_run(run_id: int, body: RunDecisionIn, key=Depends(writer)):
        """Decide on a run that needs attention: retry the interrupted step, skip it, or stop the run."""
        load_run(run_id, key)
        if engine is None:
            raise HTTPException(503, "Workflows are not running")
        try:
            message = engine.resolve(run_id, body.decision, actor(key))
        except ValueError as exc:
            raise HTTPException(409, str(exc)) from None
        return {"message": message, "run": run_dict(repo.get_run(run_id))}

    @app.post("/api/v1/incidents", status_code=201)
    def declare(body: DeclareIn, key=Depends(writer)):
        check_slug("type", body.type, config.incident_type)
        check_slug("severity", body.severity, config.severity)
        check_user(body.lead, "lead")
        when = _aware(body.next_update_at)
        if when <= clock():
            raise HTTPException(422, "next_update_at must be in the future")
        values = fields.apply({}, check_fields("declare", body.type, body.severity, body.custom_fields, None))
        decl = Declaration(body.name.strip(), body.summary, body.type, body.severity, body.current_status,
                           body.next_steps, when, values, body.private, body.drill)
        inc = run(lambda: service.declare(decl, body.lead, actor=actor(key)))
        return {"incident": show(repo.get(inc.id))}

    @app.post("/api/v1/incidents/{incident_id}/updates")
    def post_update(incident_id: int, body: UpdateIn, key=Depends(writer)):
        inc = load(incident_id, key)
        check_slug("status", body.status, lambda s: next((c for c in config.statuses if c.slug == s), None))
        check_slug("severity", body.severity, config.severity)
        when = _aware(body.next_update_at)
        if when <= clock():
            raise HTTPException(422, "next_update_at must be in the future")
        severity = body.severity or inc.severity_slug
        changes = check_fields("update", inc.type_slug, severity, body.custom_fields, inc.custom_fields)
        upd = Update(
            body.status or inc.status_slug,
            severity,
            inc.current_status if body.current_status is None else body.current_status,
            inc.next_steps if body.next_steps is None else body.next_steps,
            when,
            changes,
        )
        return {"incident": show(run(lambda: service.post_update(incident_id, upd, actor(key))))}

    @app.post("/api/v1/incidents/{incident_id}/notes", status_code=201)
    def add_note(incident_id: int, body: NoteIn, key=Depends(writer)):
        load(incident_id, key)
        run(lambda: service.add_note(incident_id, body.text, actor(key)))
        return {"ok": True}

    @app.post("/api/v1/incidents/{incident_id}/roles")
    def assign_roles(incident_id: int, body: RolesIn, key=Depends(writer)):
        inc = load(incident_id, key)
        check_user(body.lead, "lead")
        for slug, user in body.roles.items():
            if slug not in {r.slug for r in config.roles}:
                raise HTTPException(422, f"Unknown role {slug!r}; see GET /api/v1/config")
            check_user(user, f"roles.{slug}")
        assignments = dict(repo.roles(incident_id))
        assignments.update(body.roles)
        assignments["lead"] = body.lead or inc.lead_id
        return {"incident": show(run(lambda: service.assign_roles(incident_id, assignments, actor(key))))}

    @app.get("/api/v1/incidents/{incident_id}/tasks")
    def list_tasks(incident_id: int, key=Depends(reader)):
        load(incident_id, key)
        return {"tasks": [task_dict(t) for t in repo.tasks(incident_id)]}

    @app.get("/api/v1/tasks")
    def all_tasks(state: Literal["open", "done", "all"] = "open", assignee: str | None = None,
                  limit: int = Query(200, ge=1, le=1000), key=Depends(reader)):
        rows = repo.tasks(state=state, assignee=assignee, limit=limit)
        hidden = {i.id for i in repo.list_incidents(limit=100000) if i.is_private} if not key.can_read_private else set()
        return {"tasks": [task_dict(t) for t in rows if t.incident_id not in hidden]}

    @app.post("/api/v1/incidents/{incident_id}/tasks", status_code=201)
    def add_task(incident_id: int, body: TaskIn, key=Depends(writer)):
        load(incident_id, key)
        check_user(body.assignee, "assignee")
        due = _aware(body.due_at) if body.due_at else None
        task = run(lambda: service.add_task(incident_id, body.title, actor(key), assignee=body.assignee, due_at=due))
        return {"task": task_dict(task)}

    @app.patch("/api/v1/tasks/{task_id}")
    def patch_task(task_id: int, body: TaskPatch, key=Depends(writer)):
        task = repo.task(task_id)
        if task is None or not visible(repo.get(task.incident_id), key):
            raise HTTPException(404, "No such task")
        return {"task": task_dict(run(lambda: service.set_task_done(task_id, body.done, actor(key))))}

    @app.get("/api/v1/incidents/{incident_id}/retrospective", response_class=PlainTextResponse)
    def get_retro(incident_id: int, key=Depends(reader)):
        from . import retro

        inc = load(incident_id, key)
        return retro.build(inc, config=service.config, roles=repo.roles(inc.id), events=repo.events(inc.id),
                           tasks=repo.tasks(inc.id), person=lambda u: u or "unassigned", now=clock())

    @app.post("/api/v1/alerts/{source}", status_code=202)
    async def receive_alert(source: str, request: Request, key=Depends(writer)):
        """For monitoring tools: the JSON body is the alert. See alert_sources in the README."""
        from starlette.concurrency import run_in_threadpool

        body = await request.body()
        if len(body) > 256 * 1024:
            raise HTTPException(413, "Alerts can be at most 256 KB")
        try:
            payload = json.loads(body or b"{}")
        except ValueError:
            raise HTTPException(422, "The body must be JSON") from None
        try:
            return await run_in_threadpool(intake.receive, source, payload, actor=f"alert:{source}")
        except KeyError:
            raise HTTPException(404, f"No alert source called {source!r}; add it under alert_sources") from None
        except AlertError as exc:
            raise HTTPException(422, str(exc)) from None

    def _iso(value):
        return value.isoformat() if value else None

    @app.get("/api/v1/incidents/{incident_id}/forms")
    def list_forms(incident_id: int, key=Depends(reader)):
        inc = load(incident_id, key)
        by_slug = {f.slug: f for f in service.config.custom_fields}
        return {
            "forms": [{"id": f.id, "title": f.title, "description": f.description or None,
                       "fields": [{"slug": s, "name": by_slug[s].name, "type": by_slug[s].type,
                                   "required": s in f.required, "options": list(by_slug[s].options) or None}
                                  for s in f.fields]}
                      for f in service.config.forms if f.applies(inc)],
            "requests": [{"id": r.id, "form": r.form_id, "assignee": r.assignee, "due_at": _iso(r.due_at),
                          "fulfilled_at": _iso(r.fulfilled_at), "fulfilled_by": r.fulfilled_by}
                         for r in repo.form_requests(inc.id)],
            "submissions": [{"id": s.id, "form": s.form_id, "by": s.user_id, "answers": s.answers,
                             "submitted_at": _iso(s.submitted_at)} for s in repo.form_submissions(inc.id)],
        }

    @app.post("/api/v1/incidents/{incident_id}/forms/{form_id}", status_code=201)
    def submit_form(incident_id: int, form_id: str, body: FormIn, key=Depends(writer)):
        inc = load(incident_id, key)
        if service.forms is None:
            raise HTTPException(404, "Forms are not set up")
        try:
            changes, errors = service.forms.check(form_id, inc.id, body.answers)
        except IncidentError as exc:
            raise HTTPException(422, str(exc).replace("*", ""))
        if errors:
            raise HTTPException(422, {"answers": errors})
        sub = run(lambda: service.forms.submit(form_id, inc.id, actor(key), changes))
        return {"submission": {"id": sub.id, "form": sub.form_id, "by": sub.user_id, "answers": sub.answers,
                               "submitted_at": _iso(sub.submitted_at)}}

    @app.get("/api/v1/metrics")
    def get_metrics(days: int = 90, type: str = "", severity: str = "", key=Depends(reader)):
        from . import events as ev
        from . import metrics as m

        if days not in m.PERIODS:
            raise HTTPException(422, f"days must be one of {list(m.PERIODS)}")
        incs = [i for i in repo.list_incidents(limit=100000) if visible(i, key)]
        ids = {i.id for i in incs}
        data = m.Inputs(incidents=incs, tasks=[t for t in repo.tasks(limit=1_000_000) if t.incident_id in ids],
                        retros=[r for r in repo.retros() if r.incident_id in ids],
                        first_update={k: v for k, v in repo.first_timeline_at("update").items() if k in ids},
                        overdue=repo.incidents_with_event(ev.UPDATE_OVERDUE) & ids)
        return m.as_json(m.compute(data, now=clock(), days=days, config=service.config, type_slug=type,
                                   severity=severity))

    def runbook_flow():
        from .runbooks import RunbookFlow

        return service.runbooks or RunbookFlow(service)

    @app.get("/api/v1/incidents/{incident_id}/runbooks")
    def list_runbooks(incident_id: int, key=Depends(reader)):
        inc = load(incident_id, key)
        flow = runbook_flow()
        return {
            "attached": [{"id": p["id"], "title": p["title"], "done": p["done"], "total": p["total"],
                          "steps": [task_dict(t) for _, steps in p["sections"] for t in steps]}
                         for p in flow.progress(inc.id)],
            "available": [{"id": r.id, "title": r.title, "steps": len(r.steps), "auto_attach": r.auto_attach}
                          for r in flow.available(inc)],
        }

    @app.post("/api/v1/incidents/{incident_id}/runbooks/{runbook_id}", status_code=201)
    def attach_runbook(incident_id: int, runbook_id: str, key=Depends(writer)):
        inc = load(incident_id, key)
        if service.config.runbook(runbook_id) is None:
            raise HTTPException(404, f"There is no runbook {runbook_id!r}")
        tasks = run(lambda: runbook_flow().attach(inc.id, runbook_id, actor(key)))
        return {"runbook": runbook_id, "steps": [task_dict(t) for t in tasks]}

    @app.post("/api/v1/incidents/{incident_id}/resolve")
    def resolve(incident_id: int, body: ResolveIn, key=Depends(writer)):
        inc = load(incident_id, key)
        if not inc.is_open:
            raise HTTPException(409, f"{config.identifier_prefix}-{inc.id} is already resolved.")
        changes = check_fields("resolve", inc.type_slug, inc.severity_slug, body.custom_fields, inc.custom_fields)
        return {"incident": show(run(lambda: service.resolve(incident_id, body.resolution, actor(key), changes)))}

    return app
