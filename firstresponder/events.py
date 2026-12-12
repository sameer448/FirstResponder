"""Incident events. Every change to an incident is published here once: it is
stored in the event log, queued for each subscribed webhook, and handed to
in-process subscribers (the workflow engine)."""

from __future__ import annotations

import logging
from datetime import datetime, timezone
from typing import Callable

log = logging.getLogger(__name__)

DECLARED = "incident.declared"
CHANNEL_CREATED = "incident.channel_created"
UPDATED = "incident.updated"
STATUS_CHANGED = "incident.status_changed"
SEVERITY_CHANGED = "incident.severity_changed"
LEAD_CHANGED = "incident.lead_changed"
ROLES_CHANGED = "incident.roles_changed"
NOTE_ADDED = "incident.note_added"
CUSTOM_FIELD_CHANGED = "incident.custom_field_changed"
RESOLVED = "incident.resolved"
TASK_CREATED = "task.created"
TASK_COMPLETED = "task.completed"
TASK_REOPENED = "task.reopened"
UPDATE_OVERDUE = "incident.update_overdue"
RETRO_STARTED = "retro.started"
RETRO_SKIPPED = "retro.skipped"
RETRO_COMPLETED = "retro.completed"
FORM_REQUESTED = "form.requested"
FORM_SUBMITTED = "form.submitted"
RUNBOOK_ATTACHED = "runbook.attached"

EVENT_TYPES = (DECLARED, CHANNEL_CREATED, UPDATED, STATUS_CHANGED, SEVERITY_CHANGED, LEAD_CHANGED,
               ROLES_CHANGED, NOTE_ADDED, CUSTOM_FIELD_CHANGED, RESOLVED, TASK_CREATED, TASK_COMPLETED,
               TASK_REOPENED, UPDATE_OVERDUE, RETRO_STARTED, RETRO_SKIPPED, RETRO_COMPLETED, FORM_REQUESTED,
               FORM_SUBMITTED, RUNBOOK_ATTACHED)


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if value else None


def incident_dict(inc, config, roles: dict[str, str] | None = None) -> dict:
    """The public shape of an incident, shared by the API and webhook payloads."""
    def named(lookup, slug):
        found = lookup(slug)
        return {"slug": slug, "name": found.name if found else slug}

    return {
        "id": inc.id,
        "identifier": f"{config.identifier_prefix}-{inc.id}",
        "name": inc.name,
        "summary": inc.summary,
        "private": bool(getattr(inc, "is_private", False)),
        "drill": bool(getattr(inc, "is_drill", False)),
        "type": named(config.incident_type, inc.type_slug),
        "severity": named(config.severity, inc.severity_slug),
        "status": named(config.status, inc.status_slug),
        "lead": inc.lead_id,
        "declared_by": inc.declared_by,
        "roles": dict(roles or {}),
        "custom_fields": dict(inc.custom_fields or {}),
        "current_status": inc.current_status,
        "next_steps": inc.next_steps,
        "next_update_at": _iso(inc.next_update_at),
        "slack_channel": {"id": inc.channel_id, "name": inc.channel_name} if inc.channel_id else None,
        "zoom_url": inc.zoom_url,
        "update_count": inc.update_count,
        "resolution": inc.resolution or None,
        "created_at": _iso(inc.created_at),
        "resolved_at": _iso(inc.resolved_at),
    }


def event_payload(event, incident: dict | None) -> dict:
    return {
        "id": event.id,
        "type": event.type,
        "occurred_at": _iso(event.occurred_at),
        "actor": event.actor,
        "incident": incident,
        "data": event.data or {},
    }


class EventBus:
    def __init__(self, repo, config, *, webhook_routes: Callable[..., list[str]] | None = None,
                 clock: Callable[[], datetime] | None = None):
        """webhook_routes(event_type, private) -> names of the webhooks that want it."""
        self.repo = repo
        self.config = config
        self.webhook_routes = webhook_routes or (lambda _type, _private=False: [])
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._subscribers: list[Callable[[dict], None]] = []

    def subscribe(self, handler: Callable[[dict], None]) -> None:
        self._subscribers.append(handler)

    def _routes(self, event_type: str, inc) -> list[str]:
        if inc is not None and getattr(inc, "is_private", False):
            return self.webhook_routes(event_type, True)
        return self.webhook_routes(event_type)

    def publish(self, event_type: str, inc, actor: str | None, data: dict | None = None) -> dict:
        if event_type not in EVENT_TYPES:
            raise ValueError(f"Unknown event type {event_type}")
        snapshot = incident_dict(inc, self.config, self.repo.roles(inc.id)) if inc is not None else None
        stored = dict(data or {})
        stored["incident"] = snapshot  # webhooks see the incident as it was when the event happened
        event = self.repo.record_event(type=event_type, incident_id=inc.id if inc is not None else None,
                                       actor=actor, data=stored, at=self.clock(),
                                       webhooks=self._routes(event_type, inc))
        payload = event_payload(event, snapshot)
        payload["data"] = data or {}
        for handler in self._subscribers:
            try:
                handler(payload)
            except Exception:
                log.exception("Event subscriber failed for %s", event_type)
        return payload


def payload_from_stored(event) -> dict:
    data = dict(event.data or {})
    incident = data.pop("incident", None)
    return event_payload(event, incident) | {"data": data}
