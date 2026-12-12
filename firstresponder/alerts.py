"""Alerts from monitoring tools become incidents.

A tool POSTs JSON to /api/v1/alerts/<source> with a write API key. The
source's templates (see alert_sources in firstresponder.yaml) turn the alert
into an incident's name, type, severity and lead. While that incident is
open, alerts with the same dedup key are added to it instead of declaring
again. Alert content is untrusted: templates run sandboxed and everything
they produce is validated (and escaped in Slack) like any other input."""

from __future__ import annotations

import json
import logging
import re
import threading
from datetime import datetime, timedelta, timezone
from typing import Callable

from jinja2 import TemplateError

from .forms import Declaration
from .service import IncidentError

log = logging.getLogger(__name__)

MAX_STORED_PAYLOAD = 32 * 1024
_SLACK_USER = re.compile(r"^[UW][A-Z0-9]{2,}$")
_FALSY = {"", "false", "no", "0", "none", "off", "null"}


class AlertError(ValueError):
    """The alert could not be turned into an incident; safe to return to the sender."""


def truthy(text: str) -> bool:
    return str(text).strip().lower() not in _FALSY


class AlertIntake:
    def __init__(self, service, clock: Callable[[], datetime] | None = None):
        from .workflows import PLAIN_TEMPLATES

        self.service = service
        self.templates = PLAIN_TEMPLATES
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()  # one alert at a time, so duplicates cannot both declare

    @property
    def repo(self):
        return self.service.repo

    def _render(self, template: str, ctx: dict) -> str:
        if not template:
            return ""
        try:
            return str(self.templates.from_string(template).render(**ctx)).strip()
        except TemplateError as exc:
            raise AlertError(f"template error: {exc}") from None

    def receive(self, source_name: str, payload: dict, *, actor: str | None = None) -> dict:
        """Returns {"action": declared|grouped|resolved|ignored, "incident": "IR-12" or None, ...}."""
        config = self.service.config
        src = config.alert_source(source_name)
        if src is None:
            raise KeyError(source_name)
        if not isinstance(payload, dict):
            raise AlertError("the alert must be a JSON object")
        ctx = {"alert": payload, "source": src.name}
        actor = actor or f"alert:{src.name}"
        with self._lock:
            try:
                result = self._handle(src, ctx, actor)
            except (AlertError, IncidentError) as exc:
                self._store(src.name, "", None, "failed", str(exc), payload)
                raise AlertError(str(exc)) from None
        self._store(src.name, result.pop("_key"), result.pop("_incident_id"), result["action"],
                    result.get("detail", ""), payload)
        return result

    def _handle(self, src, ctx: dict, actor: str) -> dict:
        config = self.service.config
        key = self._render(src.dedup_key, ctx)[:255]
        title = " ".join(self._render(src.title, ctx).split())[:100] or f"{src.name} alert"
        resolved = truthy(self._render(src.resolve_when, ctx)) if src.resolve_when else False
        wanted = truthy(self._render(src.declare_when, ctx)) if src.declare_when else True
        existing = self.repo.open_incident_for_alert(src.name, key)
        now = self.clock()

        def out(action, inc=None, detail=""):
            return {"action": action, "incident": self.service.identifier(inc) if inc else None,
                    "detail": detail, "_key": key, "_incident_id": inc.id if inc else None}

        if resolved:
            if existing is None:
                return out("ignored", detail="resolved, but no open incident for this alert")
            self.repo.add_event(existing.id, "alert", actor, f"{src.name} reports the alert is resolved: {title}", now)
            if src.auto_resolve:
                self.service.resolve(existing.id, f"Resolved automatically: {src.name} reported the alert resolved.",
                                     actor)
                return out("resolved", existing, "incident resolved")
            self.service._post(existing.channel_id, f":bell: *{src.name}* reports the alert is resolved: "
                                                    f"{_escape(title)}")
            return out("resolved", existing, "noted on the incident")
        if not wanted:
            return out("ignored", detail="declare_when is false")
        if existing is not None:
            self.repo.add_event(existing.id, "alert", actor, f"{src.name} alert fired again: {title}", now)
            return out("grouped", existing, "added to the open incident")

        type_slug = self._render(src.type, ctx).strip().lower()
        severity = self._render(src.severity, ctx).strip().lower()
        lead = self._render(src.lead, ctx).strip()
        if config.incident_type(type_slug) is None:
            raise AlertError(f"type {type_slug!r} is not one of the incident types")
        if config.severity(severity) is None:
            raise AlertError(f"severity {severity!r} is not one of the severities")
        if not _SLACK_USER.match(lead):
            raise AlertError(f"lead {lead!r} is not a Slack user ID")
        summary = self._render(src.summary, ctx)[:2000]
        decl = Declaration(
            name=title, summary=summary, type_slug=type_slug, severity_slug=severity,
            current_status=f"Declared automatically from a {src.name} alert.", next_steps="",
            next_update=now + timedelta(minutes=config.default_next_update_minutes), custom_fields={},
            private=src.private,
        )
        inc = self.service.declare(decl, lead, actor=actor)
        self.repo.add_event(inc.id, "alert", actor, f"Declared from a {src.name} alert" +
                            (f" (key {key})" if key else ""), now)
        return out("declared", inc)

    def _store(self, source: str, key: str, incident_id, action: str, detail: str, payload: dict) -> None:
        text = json.dumps(payload, default=str)
        stored = payload if len(text) <= MAX_STORED_PAYLOAD else {"truncated": True, "size": len(text)}
        try:
            self.repo.add_alert(source=source, dedup_key=key, incident_id=incident_id, action=action, detail=detail,
                                payload=stored, at=self.clock())
        except Exception:
            log.exception("Could not record an alert from %s", source)


def _escape(text: str) -> str:
    return text.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
