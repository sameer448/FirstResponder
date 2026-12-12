"""Slack modals: declare, update and resolve. Each build_* returns a view and
each parse_* returns (result, errors) where errors are shown on the form."""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timezone

from . import fields
from .config import Config
from .db import Incident

DECLARE, UPDATE, RESOLVE, ROLES, NOTE = "fr_declare", "fr_update", "fr_resolve", "fr_roles", "fr_note"
B_NOTE = "note"
LEAD_BLOCK = "role_lead"
ACTION = "value"
B_NAME, B_SUMMARY, B_TYPE, B_SEVERITY, B_STATUS = "name", "summary", "incident_type", "severity", "status"
B_CURRENT, B_NEXT, B_UPDATE, B_RESOLUTION = "current_status", "next_steps", "next_update", "resolution"
TEXT_LIMIT = 2000


def _option(label: str, value: str) -> dict:
    return {"text": {"type": "plain_text", "text": label[:75]}, "value": value}


def _select(choices, initial: str | None) -> dict:
    options = [_option(c.name, c.slug) for c in choices][:100]
    element = {"type": "static_select", "options": options}
    chosen = next((o for o in options if o["value"] == initial), None)
    if chosen:
        element["initial_option"] = chosen
    return element


def _text(multiline: bool = False, initial: str = "", max_length: int = TEXT_LIMIT) -> dict:
    element = {"type": "plain_text_input", "multiline": multiline, "max_length": max_length}
    if initial:
        element["initial_value"] = initial[:max_length]
    return element


def _input(block_id: str, label: str, element: dict, *, optional: bool = False, hint: str | None = None) -> dict:
    block = {"type": "input", "block_id": block_id, "optional": optional,
             "label": {"type": "plain_text", "text": label}, "element": {**element, "action_id": ACTION}}
    if hint:
        block["hint"] = {"type": "plain_text", "text": hint}
    return block


def _when(default: datetime) -> dict:
    return {"type": "datetimepicker", "initial_date_time": int(default.timestamp())}


def _modal(callback_id: str, title: str, submit: str, blocks: list, metadata: str = "") -> dict:
    return {"type": "modal", "callback_id": callback_id, "private_metadata": metadata,
            "title": {"type": "plain_text", "text": title}, "submit": {"type": "plain_text", "text": submit},
            "close": {"type": "plain_text", "text": "Cancel"}, "blocks": blocks}


def pick_type(config: Config, text: str) -> str | None:
    """'/ir cybersecurity incident' preselects the Security type."""
    words = (text or "").strip().lower()
    if words:
        for t in config.incident_types:
            name = t.name.lower()
            if name in words or t.slug in words or (len(words) >= 3 and words in name):
                return t.slug
    return config.default_incident_type


def _dispatching(block: dict, on: bool) -> dict:
    """Make a select re-render the form when it changes (for conditional custom fields)."""
    if on:
        block["dispatch_action"] = True
    return block


def _field_blocks(config: Config, form: str, type_slug, severity_slug, prefill: dict,
                  answers: dict | None = None) -> list[dict]:
    """prefill: values to show in the inputs. answers: values that decide which
    fields show (the answers on the open form, when redrawing it)."""
    defs = fields.fields_for(config.custom_fields, form, type_slug, severity_slug,
                             prefill if answers is None else answers)
    redraw = fields.controllers(config.custom_fields)
    return [fields.input_block(f, form, prefill.get(f.slug), redraws=f.slug in redraw) for f in defs]


def build_declare(config: Config, *, type_slug: str | None, next_update_default: datetime,
                  severity_slug: str | None = None, answers: dict | None = None) -> dict:
    severity_slug = severity_slug or config.severities[len(config.severities) // 2].slug
    live = config.has_conditional_fields
    return _modal(DECLARE, "Declare an incident", "Declare", [
        _input(B_NAME, "Incident name", _text(max_length=100)),
        _input(B_SUMMARY, "Summary", _text(multiline=True)),
        _dispatching(_input(B_TYPE, "Incident type", _select(config.incident_types, type_slug)), live),
        _dispatching(_input(B_SEVERITY, "Severity", _select(config.severities, severity_slug)), live),
        _input(B_CURRENT, "Current status", _text(multiline=True), hint="One point per line."),
        _input(B_NEXT, "Next steps", _text(multiline=True), hint="One point per line."),
        _input(B_UPDATE, "Next update", _when(next_update_default)),
        *_field_blocks(config, "declare", type_slug, severity_slug, {}, answers or {}),
    ])


def build_update(config: Config, inc: Incident, *, next_update_default: datetime,
                 severity_slug: str | None = None, answers: dict | None = None) -> dict:
    severity_slug = severity_slug or inc.severity_slug
    return _modal(UPDATE, "Post an update", "Post update", [
        _input(B_STATUS, "Status", _select(config.statuses, inc.status_slug)),
        _dispatching(_input(B_SEVERITY, "Severity", _select(config.severities, severity_slug)),
                     config.has_conditional_fields),
        _input(B_CURRENT, "Current status", _text(multiline=True, initial=inc.current_status), hint="One point per line."),
        _input(B_NEXT, "Next steps", _text(multiline=True, initial=inc.next_steps), hint="One point per line."),
        _input(B_UPDATE, "Next update", _when(next_update_default)),
        *_field_blocks(config, "update", inc.type_slug, severity_slug, inc.custom_fields or {}, answers),
    ], metadata=str(inc.id))


def build_resolve(config: Config, inc: Incident, *, answers: dict | None = None) -> dict:
    return _modal(RESOLVE, "Resolve incident", "Resolve", [
        _input(B_RESOLUTION, "What fixed it?", _text(multiline=True)),
        *_field_blocks(config, "resolve", inc.type_slug, inc.severity_slug, inc.custom_fields or {}, answers),
    ], metadata=str(inc.id))


def selected(values: dict, block_id: str) -> str | None:
    """The option currently chosen in a select on a form (used when re-rendering)."""
    return _Values(values).choice(block_id)


def _user_picker(initial: str | None) -> dict:
    element = {"type": "users_select", "placeholder": {"type": "plain_text", "text": "Pick a person"}}
    if initial:
        element["initial_user"] = initial
    return element


def build_roles(config: Config, inc: Incident, current: dict[str, str]) -> dict:
    blocks = [_input(LEAD_BLOCK, "Incident Lead", _user_picker(inc.lead_id))]
    blocks += [_input(f"role_{r.slug}", r.name, _user_picker(current.get(r.slug)), optional=True)
               for r in config.roles]
    blocks.append({"type": "context", "elements": [{"type": "mrkdwn",
                   "text": "People given a role are added to the incident channel."}]})
    return _modal(ROLES, "Assign roles", "Save", blocks, metadata=str(inc.id))


def build_note(inc: Incident) -> dict:
    return _modal(NOTE, "Add a timeline note", "Add", [
        _input(B_NOTE, "Note", _text(multiline=True)),
    ], metadata=str(inc.id))


def parse_roles(values: dict, config: Config) -> tuple[dict[str, str | None] | None, dict]:
    """{'lead': 'U1', 'comms': 'U2', 'scribe': None, ...}"""
    def user(block: str) -> str | None:
        return ((values or {}).get(block) or {}).get(ACTION, {}).get("selected_user")

    lead = user(LEAD_BLOCK)
    if not lead:
        return None, {LEAD_BLOCK: "Every incident needs a lead."}
    out: dict[str, str | None] = {"lead": lead}
    out.update({r.slug: user(f"role_{r.slug}") for r in config.roles})
    return out, {}


def parse_note(values: dict) -> tuple[str | None, dict]:
    text = _Values(values).text(B_NOTE)
    return (text, {}) if text else (None, {B_NOTE: "Write the note."})


@dataclass(frozen=True)
class Declaration:
    name: str
    summary: str
    type_slug: str
    severity_slug: str
    current_status: str
    next_steps: str
    next_update: datetime
    custom_fields: dict = field(default_factory=dict)  # final values


@dataclass(frozen=True)
class Update:
    status_slug: str
    severity_slug: str
    current_status: str
    next_steps: str
    next_update: datetime
    custom_fields: dict = field(default_factory=dict)  # changes: slug -> value, None clears


class _Values:
    def __init__(self, values: dict):
        self.values = values or {}

    def _get(self, block: str) -> dict:
        return (self.values.get(block) or {}).get(ACTION) or {}

    def text(self, block: str) -> str:
        return (self._get(block).get("value") or "").strip()

    def choice(self, block: str) -> str | None:
        return (self._get(block).get("selected_option") or {}).get("value")

    def when(self, block: str) -> datetime | None:
        ts = self._get(block).get("selected_date_time")
        return datetime.fromtimestamp(int(ts), timezone.utc) if ts else None


def _check_choice(errors: dict, block: str, value: str | None, allowed, label: str) -> None:
    if value not in {c.slug for c in allowed}:
        errors[block] = f"Pick a {label}."


def _check_when(errors: dict, when: datetime | None, now: datetime) -> None:
    if when is None:
        errors[B_UPDATE] = "Pick when the next update is due."
    elif when <= now:
        errors[B_UPDATE] = "The next update must be in the future."


def parse_declare(values: dict, config: Config, now: datetime) -> tuple[Declaration | None, dict]:
    v, errors = _Values(values), {}
    name = v.text(B_NAME)
    if not name:
        errors[B_NAME] = "Give the incident a name."
    _check_choice(errors, B_TYPE, v.choice(B_TYPE), config.incident_types, "type")
    _check_choice(errors, B_SEVERITY, v.choice(B_SEVERITY), config.severities, "severity")
    when = v.when(B_UPDATE)
    _check_when(errors, when, now)
    custom = {}
    if B_TYPE not in errors and B_SEVERITY not in errors:
        changes, field_errors = fields.validate_slack(config.custom_fields, "declare", v.choice(B_TYPE),
                                                      v.choice(B_SEVERITY), values)
        custom = fields.apply({}, changes)
        errors.update(field_errors)
    if errors:
        return None, errors
    return Declaration(name, v.text(B_SUMMARY), v.choice(B_TYPE), v.choice(B_SEVERITY),
                       v.text(B_CURRENT), v.text(B_NEXT), when, custom), {}


def parse_update(values: dict, config: Config, now: datetime, inc: Incident) -> tuple[Update | None, dict]:
    v, errors = _Values(values), {}
    _check_choice(errors, B_STATUS, v.choice(B_STATUS), config.statuses, "status")
    _check_choice(errors, B_SEVERITY, v.choice(B_SEVERITY), config.severities, "severity")
    when = v.when(B_UPDATE)
    _check_when(errors, when, now)
    changes = {}
    if B_SEVERITY not in errors:
        changes, field_errors = fields.validate_slack(config.custom_fields, "update", inc.type_slug,
                                                      v.choice(B_SEVERITY), values, inc.custom_fields)
        errors.update(field_errors)
    if errors:
        return None, errors
    return Update(v.choice(B_STATUS), v.choice(B_SEVERITY), v.text(B_CURRENT), v.text(B_NEXT), when, changes), {}


def parse_resolve(values: dict, config: Config, inc: Incident) -> tuple[str, dict, dict]:
    """(resolution, custom field changes, errors)."""
    changes, errors = fields.validate_slack(config.custom_fields, "resolve", inc.type_slug, inc.severity_slug,
                                            values, inc.custom_fields)
    return _Values(values).text(B_RESOLUTION), changes, errors
