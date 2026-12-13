"""Incident records and their timeline. SQLite for a single small install,
Postgres (DATABASE_URL=postgresql+psycopg://...) for anything shared."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import false as sa_false
from sqlalchemy import (Boolean, DateTime, ForeignKey, Integer, JSON, String, Text, UniqueConstraint, create_engine,
                        delete, func, select, update)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, sessionmaker
from sqlalchemy.pool import StaticPool


class Base(DeclarativeBase):
    pass


class Incident(Base):
    __tablename__ = "incidents"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(200))
    summary: Mapped[str] = mapped_column(Text, default="")
    type_slug: Mapped[str] = mapped_column(String(64))
    severity_slug: Mapped[str] = mapped_column(String(64))
    status_slug: Mapped[str] = mapped_column(String(64))
    channel_id: Mapped[str | None] = mapped_column(String(32), unique=True, nullable=True)
    channel_name: Mapped[str | None] = mapped_column(String(80), nullable=True)
    declared_by: Mapped[str] = mapped_column(String(32))
    lead_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    current_status: Mapped[str] = mapped_column(Text, default="")
    next_steps: Mapped[str] = mapped_column(Text, default="")
    next_update_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    zoom_url: Mapped[str | None] = mapped_column(String(500), nullable=True)
    reminder_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    kickoff_ts: Mapped[str | None] = mapped_column(String(32), nullable=True)
    update_count: Mapped[int] = mapped_column(Integer, default=0)
    resolution: Mapped[str] = mapped_column(Text, default="")
    custom_fields: Mapped[dict] = mapped_column(JSON, default=dict)
    is_private: Mapped[bool] = mapped_column(Boolean, default=False)
    # A practice incident: no paging or tickets, left out of the metrics.
    is_drill: Mapped[bool] = mapped_column(Boolean, default=False, server_default=sa_false())
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    resolved_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    @property
    def is_open(self) -> bool:
        return self.resolved_at is None


class TimelineEvent(Base):
    __tablename__ = "timeline_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    incident_id: Mapped[int] = mapped_column(ForeignKey("incidents.id"), index=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    kind: Mapped[str] = mapped_column(String(32))
    actor: Mapped[str | None] = mapped_column(String(64), nullable=True)
    text: Mapped[str] = mapped_column(Text)


class IncidentRole(Base):
    __tablename__ = "incident_roles"

    incident_id: Mapped[int] = mapped_column(ForeignKey("incidents.id"), primary_key=True)
    role_slug: Mapped[str] = mapped_column(String(64), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(32))


class Event(Base):
    """Something that happened to an incident. Webhooks (and, later, workflows) are driven by these."""

    __tablename__ = "events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    type: Mapped[str] = mapped_column(String(64), index=True)
    incident_id: Mapped[int | None] = mapped_column(ForeignKey("incidents.id"), index=True, nullable=True)
    actor: Mapped[str | None] = mapped_column(String(64), nullable=True)
    data: Mapped[dict] = mapped_column(JSON, default=dict)
    occurred_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # When the workflow engine turned this event into queued runs (NULL: not yet; a restart picks it up).
    dispatched_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True, index=True)


class AppState(Base):
    """Small key/value settings the app keeps for itself, such as the Getting
    started checklist's progress. Settings people edit live in firstresponder.yaml."""

    __tablename__ = "app_state"

    key: Mapped[str] = mapped_column(String(64), primary_key=True)
    value: Mapped[dict | list | str | bool | None] = mapped_column(JSON, nullable=True)
    updated_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class WebhookDelivery(Base):
    """Outbox row: one event to send to one webhook, retried until it succeeds or gives up."""

    __tablename__ = "webhook_deliveries"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    event_id: Mapped[int] = mapped_column(ForeignKey("events.id"), index=True)
    webhook: Mapped[str] = mapped_column(String(64))
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)  # pending|delivered|failed
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    next_attempt_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_error: Mapped[str] = mapped_column(Text, default="")


class WorkflowRun(Base):
    """One run of a workflow whose trigger and conditions matched, with a log of its steps.

    Runs are queued in the database and executed by worker threads, so a restart
    never loses one. status: queued | running | succeeded | partial | failed |
    needs_attention | cancelled | interrupted (running when upgraded from a
    version without durable runs). definition and context are what the run was queued with, so
    editing a workflow never changes a run that already started."""

    __tablename__ = "workflow_runs"
    __table_args__ = (UniqueConstraint("event_id", "workflow_id", name="uq_workflow_runs_event_workflow"),
                      UniqueConstraint("once_key", name="uq_workflow_runs_once_key"))

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    workflow_id: Mapped[str] = mapped_column(String(64), index=True)
    trigger: Mapped[str] = mapped_column(String(64))
    event_id: Mapped[int | None] = mapped_column(ForeignKey("events.id"), nullable=True)
    incident_id: Mapped[int | None] = mapped_column(ForeignKey("incidents.id"), index=True, nullable=True)
    actor: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(16), index=True)
    steps: Mapped[list] = mapped_column(JSON, default=list)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))   # when the run was queued
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    definition: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    context: Mapped[dict | None] = mapped_column(JSON, nullable=True)
    next_step: Mapped[int] = mapped_column(Integer, default=0, server_default="0")
    available_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    lease_owner: Mapped[str | None] = mapped_column(String(80), nullable=True)
    lease_until: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    # "<workflow>:<incident>" while a once_per_incident run holds its slot (released if it fails).
    once_key: Mapped[str | None] = mapped_column(String(120), nullable=True)


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    prefix: Mapped[str] = mapped_column(String(16), unique=True)
    key_hash: Mapped[str] = mapped_column(String(64))
    can_write: Mapped[bool] = mapped_column(Boolean, default=False)
    can_read_private: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class Task(Base):
    """A follow-up task (action item) on an incident."""

    __tablename__ = "tasks"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    incident_id: Mapped[int] = mapped_column(ForeignKey("incidents.id"), index=True)
    title: Mapped[str] = mapped_column(String(300))
    assignee: Mapped[str | None] = mapped_column(String(64), nullable=True)
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    created_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    done_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    done_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    runbook: Mapped[str | None] = mapped_column(String(64), nullable=True, index=True)   # step of this runbook
    section: Mapped[str | None] = mapped_column(String(80), nullable=True)

    @property
    def is_done(self) -> bool:
        return self.done_at is not None


class User(Base):
    """A web UI account. admin: everything; viewer: read incidents, add notes and tasks."""

    __tablename__ = "users"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True)
    password_hash: Mapped[str] = mapped_column(String(255))
    role: Mapped[str] = mapped_column(String(16))
    disabled: Mapped[bool] = mapped_column(Boolean, default=False)
    email: Mapped[str | None] = mapped_column(String(254), nullable=True, index=True)
    sso_subject: Mapped[str | None] = mapped_column(String(255), nullable=True, unique=True)  # issuer|sub
    slack_user_id: Mapped[str | None] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_login_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class WebSession(Base):
    __tablename__ = "web_sessions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    token_hash: Mapped[str] = mapped_column(String(64), unique=True)
    user_id: Mapped[int] = mapped_column(ForeignKey("users.id"), index=True)
    csrf: Mapped[str] = mapped_column(String(64))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    expires_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ConfigRevision(Base):
    """Every settings or workflow change saved from the web UI: who, when, and the full new text."""

    __tablename__ = "config_revisions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    target: Mapped[str] = mapped_column(String(200))  # "config" or "workflows/<file>"
    actor: Mapped[str] = mapped_column(String(64))
    summary: Mapped[str] = mapped_column(String(300), default="")
    content: Mapped[str] = mapped_column(Text)  # "" when a file was deleted
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


def _utc(value: datetime | None) -> datetime | None:
    """SQLite drops the time zone; every stored time is UTC."""
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


class AuditEntry(Base):
    """Who did or saw what: sign-ins, incident views, exports, settings and API calls."""

    __tablename__ = "audit_log"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    actor: Mapped[str] = mapped_column(String(128), index=True)
    action: Mapped[str] = mapped_column(String(64), index=True)
    target: Mapped[str] = mapped_column(String(200), default="")
    ip: Mapped[str] = mapped_column(String(64), default="")
    outcome: Mapped[str] = mapped_column(String(16), default="ok")  # ok | denied | failed
    detail: Mapped[dict] = mapped_column(JSON, default=dict)


class Alert(Base):
    """An alert received from a monitoring tool, and what was done with it."""

    __tablename__ = "alerts"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    source: Mapped[str] = mapped_column(String(64), index=True)
    dedup_key: Mapped[str] = mapped_column(String(255), default="", index=True)
    incident_id: Mapped[int | None] = mapped_column(ForeignKey("incidents.id"), nullable=True, index=True)
    action: Mapped[str] = mapped_column(String(32))  # declared | grouped | resolved | ignored | failed
    detail: Mapped[str] = mapped_column(Text, default="")
    payload: Mapped[dict] = mapped_column(JSON, default=dict)
    received_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class Retro(Base):
    """A retrospective for one incident: collecting input, under review, complete or skipped."""

    __tablename__ = "retros"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    incident_id: Mapped[int] = mapped_column(ForeignKey("incidents.id"), unique=True)
    status: Mapped[str] = mapped_column(String(16))  # offered | collecting | review | complete | skipped
    facilitator: Mapped[str | None] = mapped_column(String(64), nullable=True)
    started_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    started_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    reminded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    skipped_reason: Mapped[str] = mapped_column(Text, default="")
    card_ts: Mapped[str | None] = mapped_column(String(32), nullable=True)   # the retro message in the channel
    summary: Mapped[dict] = mapped_column(JSON, default=dict)                # themes, proposed follow-ups, ai flag
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class RetroResponse(Base):
    __tablename__ = "retro_responses"

    retro_id: Mapped[int] = mapped_column(ForeignKey("retros.id"), primary_key=True)
    user_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    answers: Mapped[dict] = mapped_column(JSON, default=dict)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class FormRequest(Base):
    """Someone was asked to fill in a custom form (by a workflow or a person)."""

    __tablename__ = "form_requests"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    incident_id: Mapped[int] = mapped_column(ForeignKey("incidents.id"), index=True)
    form_id: Mapped[str] = mapped_column(String(64))
    assignee: Mapped[str | None] = mapped_column(String(64), nullable=True)
    requested_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    note: Mapped[str] = mapped_column(Text, default="")
    due_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    message_ts: Mapped[str | None] = mapped_column(String(32), nullable=True)
    reminded_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    fulfilled_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    fulfilled_by: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class FormSubmission(Base):
    __tablename__ = "form_submissions"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    incident_id: Mapped[int] = mapped_column(ForeignKey("incidents.id"), index=True)
    form_id: Mapped[str] = mapped_column(String(64))
    user_id: Mapped[str] = mapped_column(String(64))
    answers: Mapped[dict] = mapped_column(JSON, default=dict)
    request_id: Mapped[int | None] = mapped_column(ForeignKey("form_requests.id"), nullable=True)
    submitted_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


def _fix_dates(row, *attrs):
    if row is not None:
        for attr in attrs:
            setattr(row, attr, _utc(getattr(row, attr)))
    return row


def _fix_retro(r):
    if r is not None:
        for attr in ("started_at", "due_at", "reminded_at", "closed_at", "created_at"):
            setattr(r, attr, _utc(getattr(r, attr)))
    return r


def _fix_task(task: Task | None) -> Task | None:
    if task is not None:
        for attr in ("created_at", "due_at", "done_at"):
            setattr(task, attr, _utc(getattr(task, attr)))
    return task


def _fix(inc: Incident | None) -> Incident | None:
    if inc is not None:
        for attr in ("created_at", "resolved_at", "next_update_at"):
            setattr(inc, attr, _utc(getattr(inc, attr)))
    return inc


class Repository:
    def __init__(self, url: str = "sqlite://"):
        kwargs: dict = {}
        if url.startswith("sqlite"):
            kwargs["connect_args"] = {"check_same_thread": False}
            if url in ("sqlite://", "sqlite:///:memory:"):
                kwargs["poolclass"] = StaticPool
        self.engine = create_engine(url, **kwargs)
        from .migrate import upgrade

        upgrade(self.engine)
        self._session = sessionmaker(self.engine, expire_on_commit=False)

    def create(self, **fields) -> Incident:
        with self._session.begin() as s:
            inc = Incident(**fields)
            s.add(inc)
            s.flush()
            s.refresh(inc)
        return _fix(inc)

    def get(self, incident_id: int) -> Incident | None:
        with self._session() as s:
            return _fix(s.get(Incident, incident_id))

    def by_channel(self, channel_id: str) -> Incident | None:
        with self._session() as s:
            return _fix(s.scalars(select(Incident).where(Incident.channel_id == channel_id)).first())

    def update(self, incident_id: int, **fields) -> Incident:
        with self._session.begin() as s:
            inc = s.get(Incident, incident_id)
            if inc is None:
                raise KeyError(incident_id)
            for key, value in fields.items():
                setattr(inc, key, value)
            s.flush()
            s.refresh(inc)
        return _fix(inc)

    def open_incidents(self) -> list[Incident]:
        return self.list_incidents(state="open", limit=1000)

    def list_incidents(self, *, state: str = "all", limit: int = 50, before_id: int | None = None) -> list[Incident]:
        """Newest first. state: open | resolved | all. Page with before_id."""
        query = select(Incident).order_by(Incident.id.desc()).limit(limit)
        if state == "open":
            query = query.where(Incident.resolved_at.is_(None))
        elif state == "resolved":
            query = query.where(Incident.resolved_at.is_not(None))
        if before_id is not None:
            query = query.where(Incident.id < before_id)
        with self._session() as s:
            return [_fix(r) for r in s.scalars(query).all()]

    def roles(self, incident_id: int) -> dict[str, str]:
        with self._session() as s:
            rows = s.scalars(select(IncidentRole).where(IncidentRole.incident_id == incident_id)).all()
            return {r.role_slug: r.user_id for r in rows}

    def set_role(self, incident_id: int, role_slug: str, user_id: str | None) -> None:
        with self._session.begin() as s:
            row = s.get(IncidentRole, (incident_id, role_slug))
            if user_id is None:
                if row is not None:
                    s.delete(row)
            elif row is None:
                s.add(IncidentRole(incident_id=incident_id, role_slug=role_slug, user_id=user_id))
            else:
                row.user_id = user_id

    def add_event(self, incident_id: int, kind: str, actor: str | None, text: str, at: datetime) -> None:
        with self._session.begin() as s:
            s.add(TimelineEvent(incident_id=incident_id, kind=kind, actor=actor, text=text, at=at))

    def events(self, incident_id: int) -> list[TimelineEvent]:
        with self._session() as s:
            rows = s.scalars(
                select(TimelineEvent).where(TimelineEvent.incident_id == incident_id).order_by(TimelineEvent.id)
            ).all()
            for r in rows:
                r.at = _utc(r.at)
            return list(rows)

    # ---- event log and webhook outbox -----------------------------------------

    def record_event(self, *, type: str, incident_id: int | None, actor: str | None, data: dict,
                     at: datetime, webhooks: list[str]) -> Event:
        """Store the event and queue one delivery per subscribed webhook, atomically."""
        with self._session.begin() as s:
            event = Event(type=type, incident_id=incident_id, actor=actor, data=data, occurred_at=at)
            s.add(event)
            s.flush()
            for name in webhooks:
                s.add(WebhookDelivery(event_id=event.id, webhook=name, status="pending", attempts=0,
                                      next_attempt_at=at, last_error=""))
        event.occurred_at = _utc(event.occurred_at)
        return event

    def events_after(self, after_id: int = 0, limit: int = 100, incident_id: int | None = None) -> list[Event]:
        query = select(Event).where(Event.id > after_id).order_by(Event.id).limit(limit)
        if incident_id is not None:
            query = query.where(Event.incident_id == incident_id)
        with self._session() as s:
            rows = list(s.scalars(query).all())
        for r in rows:
            r.occurred_at = _utc(r.occurred_at)
        return rows

    def due_deliveries(self, now: datetime, limit: int = 20) -> list[tuple[WebhookDelivery, Event]]:
        with self._session() as s:
            rows = s.execute(
                select(WebhookDelivery, Event).join(Event, Event.id == WebhookDelivery.event_id)
                .where(WebhookDelivery.status == "pending", WebhookDelivery.next_attempt_at <= now)
                .order_by(WebhookDelivery.id).limit(limit)
            ).all()
        out = []
        for delivery, event in rows:
            delivery.next_attempt_at = _utc(delivery.next_attempt_at)
            event.occurred_at = _utc(event.occurred_at)
            out.append((delivery, event))
        return out

    def finish_delivery(self, delivery_id: int, *, status: str, attempts: int, next_attempt_at: datetime,
                        last_error: str = "") -> None:
        with self._session.begin() as s:
            d = s.get(WebhookDelivery, delivery_id)
            d.status, d.attempts, d.next_attempt_at, d.last_error = status, attempts, next_attempt_at, last_error[:2000]

    def deliveries(self, event_id: int | None = None) -> list[WebhookDelivery]:
        query = select(WebhookDelivery).order_by(WebhookDelivery.id)
        if event_id is not None:
            query = query.where(WebhookDelivery.event_id == event_id)
        with self._session() as s:
            return list(s.scalars(query).all())

    # ---- workflow runs --------------------------------------------------------

    # ---- durable workflow runs ------------------------------------------------------------------

    def _insert_ignore(self, table, values: dict):
        """INSERT that does nothing on a unique conflict; returns the new id or None."""
        if self.engine.dialect.name == "postgresql":
            from sqlalchemy.dialects.postgresql import insert
        else:
            from sqlalchemy.dialects.sqlite import insert
        return insert(table).values(**values).on_conflict_do_nothing().returning(table.id)

    def enqueue_runs(self, runs: list[dict], *, event_id: int | None = None, at: datetime | None = None) -> list[int]:
        """Queue runs (skipping any that would duplicate a run of the same event and
        workflow, or take a once-per-incident slot that is held), and mark the event
        dispatched, in one transaction. Returns the ids of the runs created."""
        created = []
        with self._session.begin() as s:
            for values in runs:
                run_id = s.execute(self._insert_ignore(WorkflowRun, {
                    "status": "queued", "steps": [], "next_step": 0, "event_id": event_id, **values})).scalar()
                if run_id is not None:
                    created.append(run_id)
            if event_id is not None:
                s.execute(update(Event).where(Event.id == event_id, Event.dispatched_at.is_(None))
                          .values(dispatched_at=at))
        return created

    def undispatched_events(self, since: datetime, limit: int = 100) -> list[Event]:
        with self._session() as s:
            rows = list(s.scalars(select(Event).where(Event.dispatched_at.is_(None), Event.occurred_at >= since)
                                  .order_by(Event.id).limit(limit)).all())
        for r in rows:
            r.occurred_at = _utc(r.occurred_at)
        return rows

    def skip_stale_events(self, before: datetime, at: datetime) -> int:
        """Mark events too old to dispatch after an outage as handled, without running anything."""
        with self._session.begin() as s:
            return s.execute(update(Event).where(Event.dispatched_at.is_(None), Event.occurred_at < before)
                             .values(dispatched_at=at)).rowcount

    def get_run(self, run_id: int) -> WorkflowRun | None:
        with self._session() as s:
            run = s.get(WorkflowRun, run_id)
        if run is not None:
            for attr in ("started_at", "finished_at", "available_at", "lease_until"):
                setattr(run, attr, _utc(getattr(run, attr)))
        return run

    def get_state(self, key: str, default=None):
        with self._session() as s:
            row = s.get(AppState, key)
            return default if row is None or row.value is None else row.value

    def set_state(self, key: str, value, at: datetime | None = None) -> None:
        with self._session.begin() as s:
            row = s.get(AppState, key)
            if row is None:
                s.add(AppState(key=key, value=value, updated_at=at))
            else:
                row.value, row.updated_at = value, at

    def runs_with_status(self, statuses, limit: int = 200) -> list[WorkflowRun]:
        with self._session() as s:
            rows = list(s.scalars(select(WorkflowRun).where(WorkflowRun.status.in_(tuple(statuses)))
                                  .order_by(WorkflowRun.id).limit(limit)).all())
        for r in rows:
            r.started_at, r.finished_at = _utc(r.started_at), _utc(r.finished_at)
        return rows

    def due_run_ids(self, now: datetime, limit: int = 10) -> list[int]:
        with self._session() as s:
            return list(s.scalars(select(WorkflowRun.id).where(
                WorkflowRun.status == "queued",
                (WorkflowRun.available_at.is_(None)) | (WorkflowRun.available_at <= now))
                .order_by(WorkflowRun.id).limit(limit)).all())

    def claim_run(self, run_id: int, owner: str, *, now: datetime, lease_until: datetime) -> bool:
        """Take a queued, due run. Exactly one caller wins, whatever the number of workers."""
        with self._session.begin() as s:
            return s.execute(update(WorkflowRun).where(
                WorkflowRun.id == run_id, WorkflowRun.status == "queued",
                (WorkflowRun.available_at.is_(None)) | (WorkflowRun.available_at <= now))
                .values(status="running", lease_owner=owner, lease_until=lease_until)).rowcount == 1

    def save_run(self, run_id: int, owner: str, **values) -> bool:
        """Update a run this worker holds. False if the claim was lost (another
        worker recovered it), in which case nothing is written."""
        with self._session.begin() as s:
            return s.execute(update(WorkflowRun).where(
                WorkflowRun.id == run_id, WorkflowRun.status == "running", WorkflowRun.lease_owner == owner)
                .values(**values)).rowcount == 1

    def expired_runs(self, now: datetime, limit: int = 20) -> list[WorkflowRun]:
        with self._session() as s:
            rows = list(s.scalars(select(WorkflowRun).where(WorkflowRun.status == "running",
                                                            WorkflowRun.lease_until < now)
                                  .order_by(WorkflowRun.id).limit(limit)).all())
        for r in rows:
            r.started_at, r.lease_until = _utc(r.started_at), _utc(r.lease_until)
        return rows

    def update_run_if(self, run_id: int, *, where_status: str, where_owner: str | None = None, **values) -> bool:
        """Change a run only if it is still in where_status (and, if given, held by where_owner)."""
        query = update(WorkflowRun).where(WorkflowRun.id == run_id, WorkflowRun.status == where_status)
        if where_owner is not None:
            query = query.where(WorkflowRun.lease_owner == where_owner)
        with self._session.begin() as s:
            return s.execute(query.values(**values)).rowcount == 1

    def runs(self, *, incident_id: int | None = None, workflow_id: str | None = None,
             limit: int = 50) -> list[WorkflowRun]:
        query = select(WorkflowRun).order_by(WorkflowRun.id.desc()).limit(limit)
        if incident_id is not None:
            query = query.where(WorkflowRun.incident_id == incident_id)
        if workflow_id is not None:
            query = query.where(WorkflowRun.workflow_id == workflow_id)
        with self._session() as s:
            rows = list(s.scalars(query).all())
        for r in rows:
            r.started_at, r.finished_at = _utc(r.started_at), _utc(r.finished_at)
        return rows

    # ---- API keys ---------------------------------------------------------------

    def add_api_key(self, *, name: str, prefix: str, key_hash: str, can_write: bool, at: datetime,
                    can_read_private: bool = False) -> ApiKey:
        with self._session.begin() as s:
            key = ApiKey(name=name, prefix=prefix, key_hash=key_hash, can_write=can_write, created_at=at,
                         can_read_private=can_read_private)
            s.add(key)
        return key

    def api_key_by_prefix(self, prefix: str) -> ApiKey | None:
        with self._session() as s:
            return s.scalars(select(ApiKey).where(ApiKey.prefix == prefix)).first()

    def api_keys(self) -> list[ApiKey]:
        with self._session() as s:
            return list(s.scalars(select(ApiKey).order_by(ApiKey.id)).all())

    def touch_api_key(self, key_id: int, at: datetime) -> None:
        with self._session.begin() as s:
            s.get(ApiKey, key_id).last_used_at = at

    def revoke_api_key(self, name: str, at: datetime) -> bool:
        with self._session.begin() as s:
            key = s.scalars(select(ApiKey).where(ApiKey.name == name, ApiKey.revoked_at.is_(None))).first()
            if key is None:
                return False
            key.revoked_at = at
            return True


    # ---- tasks ------------------------------------------------------------------

    def add_task(self, *, incident_id: int, title: str, assignee: str | None, due_at: datetime | None,
                 created_by: str | None, at: datetime, runbook: str | None = None,
                 section: str | None = None) -> Task:
        with self._session.begin() as s:
            task = Task(incident_id=incident_id, title=title, assignee=assignee, due_at=due_at,
                        created_by=created_by, created_at=at, runbook=runbook, section=section)
            s.add(task)
            s.flush()
            s.refresh(task)
        return _fix_task(task)

    def add_tasks(self, rows: list[dict]) -> list[Task]:
        """Several tasks in one transaction (a runbook's steps)."""
        with self._session.begin() as s:
            tasks = [Task(**row) for row in rows]
            s.add_all(tasks)
            s.flush()
            for t in tasks:
                s.refresh(t)
        return [_fix_task(t) for t in tasks]

    def runbooks_attached(self, incident_id: int) -> list[str]:
        with self._session() as s:
            rows = s.execute(select(Task.runbook).where(Task.incident_id == incident_id, Task.runbook.is_not(None))
                             .group_by(Task.runbook).order_by(func.min(Task.id))).all()
        return [r[0] for r in rows]

    def first_timeline_at(self, kind: str) -> dict[int, datetime]:
        """incident id -> when its first timeline entry of this kind happened (e.g. the first update)."""
        with self._session() as s:
            rows = s.execute(select(TimelineEvent.incident_id, func.min(TimelineEvent.at))
                             .where(TimelineEvent.kind == kind).group_by(TimelineEvent.incident_id)).all()
        return {i: _utc(at) for i, at in rows}

    def incidents_with_event(self, event_type: str) -> set[int]:
        with self._session() as s:
            rows = s.execute(select(Event.incident_id).where(Event.type == event_type, Event.incident_id.is_not(None))
                             .distinct()).all()
        return {r[0] for r in rows}

    def task(self, task_id: int) -> Task | None:
        with self._session() as s:
            return _fix_task(s.get(Task, task_id))

    def tasks(self, incident_id: int | None = None, *, state: str = "all", assignee: str | None = None,
              limit: int = 500) -> list[Task]:
        """Oldest first. state: open | done | all."""
        query = select(Task).order_by(Task.id).limit(limit)
        if incident_id is not None:
            query = query.where(Task.incident_id == incident_id)
        if state == "open":
            query = query.where(Task.done_at.is_(None))
        elif state == "done":
            query = query.where(Task.done_at.is_not(None))
        if assignee is not None:
            query = query.where(Task.assignee == assignee)
        with self._session() as s:
            return [_fix_task(t) for t in s.scalars(query).all()]

    def update_task(self, task_id: int, **fields) -> Task:
        with self._session.begin() as s:
            task = s.get(Task, task_id)
            if task is None:
                raise KeyError(task_id)
            for key, value in fields.items():
                setattr(task, key, value)
            s.flush()
            s.refresh(task)
        return _fix_task(task)

    def task_counts(self, incident_id: int) -> tuple[int, int]:
        """(done, total)"""
        rows = self.tasks(incident_id)
        return sum(1 for t in rows if t.is_done), len(rows)

    # ---- web users and sessions --------------------------------------------------

    def add_user(self, *, username: str, password_hash: str, role: str, at: datetime) -> User:
        with self._session.begin() as s:
            user = User(username=username, password_hash=password_hash, role=role, disabled=False, created_at=at)
            s.add(user)
            s.flush()
            s.refresh(user)
        return user

    def user(self, user_id: int) -> User | None:
        with self._session() as s:
            return s.get(User, user_id)

    def user_by_name(self, username: str) -> User | None:
        with self._session() as s:
            return s.scalars(select(User).where(User.username == username)).first()

    def users(self) -> list[User]:
        with self._session() as s:
            return list(s.scalars(select(User).order_by(User.username)).all())

    def update_user(self, user_id: int, **fields) -> User:
        with self._session.begin() as s:
            user = s.get(User, user_id)
            if user is None:
                raise KeyError(user_id)
            for key, value in fields.items():
                setattr(user, key, value)
            s.flush()
            s.refresh(user)
        return user

    def add_session(self, *, token_hash: str, user_id: int, csrf: str, at: datetime, expires_at: datetime) -> None:
        with self._session.begin() as s:
            s.add(WebSession(token_hash=token_hash, user_id=user_id, csrf=csrf, created_at=at, expires_at=expires_at))

    def session_by_hash(self, token_hash: str) -> WebSession | None:
        with self._session() as s:
            row = s.scalars(select(WebSession).where(WebSession.token_hash == token_hash)).first()
        if row is not None:
            row.expires_at, row.created_at = _utc(row.expires_at), _utc(row.created_at)
        return row

    def delete_sessions(self, *, token_hash: str | None = None, user_id: int | None = None,
                        expired_before: datetime | None = None) -> None:
        query = delete(WebSession)
        if token_hash is not None:
            query = query.where(WebSession.token_hash == token_hash)
        if user_id is not None:
            query = query.where(WebSession.user_id == user_id)
        if expired_before is not None:
            query = query.where(WebSession.expires_at < expired_before)
        with self._session.begin() as s:
            s.execute(query)

    # ---- settings revisions ----------------------------------------------------------

    def add_revision(self, *, target: str, actor: str, summary: str, content: str, at: datetime) -> ConfigRevision:
        with self._session.begin() as s:
            rev = ConfigRevision(target=target, actor=actor, summary=summary[:300], content=content, at=at)
            s.add(rev)
            s.flush()
            s.refresh(rev)
        return rev

    def revisions(self, target: str | None = None, limit: int = 50) -> list[ConfigRevision]:
        query = select(ConfigRevision).order_by(ConfigRevision.id.desc()).limit(limit)
        if target is not None:
            query = query.where(ConfigRevision.target == target)
        with self._session() as s:
            rows = list(s.scalars(query).all())
        for r in rows:
            r.at = _utc(r.at)
        return rows

    def revision(self, revision_id: int) -> ConfigRevision | None:
        with self._session() as s:
            rev = s.get(ConfigRevision, revision_id)
        if rev is not None:
            rev.at = _utc(rev.at)
        return rev

    def user_by_sso(self, subject: str) -> User | None:
        with self._session() as s:
            return s.scalars(select(User).where(User.sso_subject == subject)).first()

    def user_by_email(self, email: str) -> User | None:
        with self._session() as s:
            return s.scalars(select(User).where(User.email == email)).first()

    def add_sso_user(self, *, username: str, email: str, subject: str, slack_user_id: str | None, role: str,
                     at: datetime) -> User:
        with self._session.begin() as s:
            user = User(username=username, password_hash="!sso", role=role, disabled=False, email=email,
                        sso_subject=subject, slack_user_id=slack_user_id, created_at=at)
            s.add(user)
            s.flush()
            s.refresh(user)
        return user

    # ---- audit log ------------------------------------------------------------------------

    def add_audit(self, *, at: datetime, actor: str, action: str, target: str = "", ip: str = "",
                  outcome: str = "ok", detail: dict | None = None) -> AuditEntry:
        with self._session.begin() as s:
            entry = AuditEntry(at=at, actor=actor[:128], action=action[:64], target=(target or "")[:200],
                               ip=(ip or "")[:64], outcome=outcome, detail=detail or {})
            s.add(entry)
            s.flush()
            s.refresh(entry)
        entry.at = _utc(entry.at)
        return entry

    def audit(self, *, limit: int = 200, before_id: int | None = None, actor: str | None = None,
              action: str | None = None, since: datetime | None = None) -> list[AuditEntry]:
        query = select(AuditEntry).order_by(AuditEntry.id.desc()).limit(limit)
        if before_id is not None:
            query = query.where(AuditEntry.id < before_id)
        if actor:
            query = query.where(AuditEntry.actor == actor)
        if action:
            query = query.where(AuditEntry.action.startswith(action))
        if since is not None:
            query = query.where(AuditEntry.at >= since)
        with self._session() as s:
            rows = list(s.scalars(query).all())
        for r in rows:
            r.at = _utc(r.at)
        return rows

    # ---- alerts ----------------------------------------------------------------------------

    def add_alert(self, *, source: str, dedup_key: str, incident_id: int | None, action: str, detail: str,
                  payload: dict, at: datetime) -> Alert:
        with self._session.begin() as s:
            alert = Alert(source=source, dedup_key=dedup_key[:255], incident_id=incident_id, action=action,
                          detail=detail[:2000], payload=payload, received_at=at)
            s.add(alert)
            s.flush()
            s.refresh(alert)
        alert.received_at = _utc(alert.received_at)
        return alert

    def open_incident_for_alert(self, source: str, dedup_key: str) -> Incident | None:
        """The open incident an earlier alert with this key declared, if any."""
        if not dedup_key:
            return None
        with self._session() as s:
            row = s.execute(
                select(Incident).join(Alert, Alert.incident_id == Incident.id)
                .where(Alert.source == source, Alert.dedup_key == dedup_key, Alert.action == "declared",
                       Incident.resolved_at.is_(None))
                .order_by(Alert.id.desc()).limit(1)
            ).scalars().first()
        return _fix(row)

    def alerts(self, *, source: str | None = None, incident_id: int | None = None, limit: int = 100) -> list[Alert]:
        query = select(Alert).order_by(Alert.id.desc()).limit(limit)
        if source:
            query = query.where(Alert.source == source)
        if incident_id is not None:
            query = query.where(Alert.incident_id == incident_id)
        with self._session() as s:
            rows = list(s.scalars(query).all())
        for r in rows:
            r.received_at = _utc(r.received_at)
        return rows

    def latest_event(self, incident_id: int, kind: str) -> TimelineEvent | None:
        with self._session() as s:
            row = s.scalars(select(TimelineEvent).where(TimelineEvent.incident_id == incident_id,
                                                        TimelineEvent.kind == kind)
                            .order_by(TimelineEvent.id.desc()).limit(1)).first()
        if row is not None:
            row.at = _utc(row.at)
        return row

    def has_event(self, incident_id: int, event_type: str, since: datetime | None = None) -> bool:
        query = select(Event.id).where(Event.incident_id == incident_id, Event.type == event_type)
        if since is not None:
            query = query.where(Event.occurred_at >= since)
        with self._session() as s:
            return s.execute(query.limit(1)).first() is not None

    def last_run(self, workflow_id: str, incident_id: int) -> WorkflowRun | None:
        with self._session() as s:
            row = s.scalars(select(WorkflowRun).where(WorkflowRun.workflow_id == workflow_id,
                                                      WorkflowRun.incident_id == incident_id)
                            .order_by(WorkflowRun.id.desc()).limit(1)).first()
        if row is not None:
            row.started_at, row.finished_at = _utc(row.started_at), _utc(row.finished_at)
        return row

    # ---- retrospectives ------------------------------------------------------------------------

    def retro_for(self, incident_id: int) -> Retro | None:
        with self._session() as s:
            return _fix_retro(s.scalars(select(Retro).where(Retro.incident_id == incident_id)).first())

    def retro(self, retro_id: int) -> Retro | None:
        with self._session() as s:
            return _fix_retro(s.get(Retro, retro_id))

    def add_retro(self, **fields) -> Retro:
        with self._session.begin() as s:
            r = Retro(**fields)
            s.add(r)
            s.flush()
            s.refresh(r)
        return _fix_retro(r)

    def update_retro(self, retro_id: int, **fields) -> Retro:
        with self._session.begin() as s:
            r = s.get(Retro, retro_id)
            for key, value in fields.items():
                setattr(r, key, value)
            s.flush()
            s.refresh(r)
        return _fix_retro(r)

    def retros(self, *, statuses: tuple[str, ...] | None = None) -> list[Retro]:
        query = select(Retro).order_by(Retro.id)
        if statuses:
            query = query.where(Retro.status.in_(statuses))
        with self._session() as s:
            return [_fix_retro(r) for r in s.scalars(query).all()]

    def save_retro_response(self, retro_id: int, user_id: str, answers: dict, at: datetime) -> None:
        with self._session.begin() as s:
            row = s.get(RetroResponse, (retro_id, user_id))
            if row is None:
                s.add(RetroResponse(retro_id=retro_id, user_id=user_id, answers=answers, updated_at=at))
            else:
                row.answers, row.updated_at = answers, at

    def retro_responses(self, retro_id: int) -> list[RetroResponse]:
        with self._session() as s:
            rows = list(s.scalars(select(RetroResponse).where(RetroResponse.retro_id == retro_id)
                                  .order_by(RetroResponse.updated_at)).all())
        for r in rows:
            r.updated_at = _utc(r.updated_at)
        return rows

    # ---- custom forms ------------------------------------------------------------------------

    _REQ_DATES = ("due_at", "reminded_at", "fulfilled_at", "created_at")

    def add_form_request(self, **fields) -> FormRequest:
        with self._session.begin() as s:
            r = FormRequest(**fields)
            s.add(r)
            s.flush()
            s.refresh(r)
        return _fix_dates(r, *self._REQ_DATES)

    def form_request(self, request_id: int) -> FormRequest | None:
        with self._session() as s:
            return _fix_dates(s.get(FormRequest, request_id), *self._REQ_DATES)

    def update_form_request(self, request_id: int, **fields) -> FormRequest:
        with self._session.begin() as s:
            r = s.get(FormRequest, request_id)
            for key, value in fields.items():
                setattr(r, key, value)
            s.flush()
            s.refresh(r)
        return _fix_dates(r, *self._REQ_DATES)

    def form_requests(self, incident_id: int | None = None, *, open_only: bool = False) -> list[FormRequest]:
        query = select(FormRequest).order_by(FormRequest.id)
        if incident_id is not None:
            query = query.where(FormRequest.incident_id == incident_id)
        if open_only:
            query = query.where(FormRequest.fulfilled_at.is_(None))
        with self._session() as s:
            return [_fix_dates(r, *self._REQ_DATES) for r in s.scalars(query).all()]

    def add_form_submission(self, **fields) -> FormSubmission:
        with self._session.begin() as s:
            sub = FormSubmission(**fields)
            s.add(sub)
            s.flush()
            s.refresh(sub)
        return _fix_dates(sub, "submitted_at")

    def form_submissions(self, incident_id: int) -> list[FormSubmission]:
        with self._session() as s:
            rows = list(s.scalars(select(FormSubmission).where(FormSubmission.incident_id == incident_id)
                                  .order_by(FormSubmission.id)).all())
        return [_fix_dates(r, "submitted_at") for r in rows]
