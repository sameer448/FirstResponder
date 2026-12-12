"""Incident records and their timeline. SQLite for a single small install,
Postgres (DATABASE_URL=postgresql+psycopg://...) for anything shared."""

from __future__ import annotations

from datetime import datetime, timezone

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Integer, String, Text, create_engine, select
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
    """One run of a workflow whose trigger and conditions matched, with a log of its steps."""

    __tablename__ = "workflow_runs"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    workflow_id: Mapped[str] = mapped_column(String(64), index=True)
    trigger: Mapped[str] = mapped_column(String(64))
    event_id: Mapped[int | None] = mapped_column(ForeignKey("events.id"), nullable=True)
    incident_id: Mapped[int | None] = mapped_column(ForeignKey("incidents.id"), index=True, nullable=True)
    actor: Mapped[str | None] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(16))  # running | succeeded | failed
    steps: Mapped[list] = mapped_column(JSON, default=list)
    started_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    finished_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    name: Mapped[str] = mapped_column(String(64), unique=True)
    prefix: Mapped[str] = mapped_column(String(16), unique=True)
    key_hash: Mapped[str] = mapped_column(String(64))
    can_write: Mapped[bool] = mapped_column(Boolean, default=False)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    last_used_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    revoked_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


def _utc(value: datetime | None) -> datetime | None:
    """SQLite drops the time zone; every stored time is UTC."""
    if value is not None and value.tzinfo is None:
        return value.replace(tzinfo=timezone.utc)
    return value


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

    def start_run(self, *, workflow_id: str, trigger: str, event_id: int | None, incident_id: int | None,
                  actor: str | None, at: datetime) -> int:
        with self._session.begin() as s:
            run = WorkflowRun(workflow_id=workflow_id, trigger=trigger, event_id=event_id, incident_id=incident_id,
                              actor=actor, status="running", steps=[], started_at=at)
            s.add(run)
            s.flush()
            return run.id

    def finish_run(self, run_id: int, *, status: str, steps: list, at: datetime) -> None:
        with self._session.begin() as s:
            run = s.get(WorkflowRun, run_id)
            run.status, run.steps, run.finished_at = status, steps, at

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

    def add_api_key(self, *, name: str, prefix: str, key_hash: str, can_write: bool, at: datetime) -> ApiKey:
        with self._session.begin() as s:
            key = ApiKey(name=name, prefix=prefix, key_hash=key_hash, can_write=can_write, created_at=at)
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
