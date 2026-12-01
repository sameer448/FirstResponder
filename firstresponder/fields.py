"""Custom fields: definitions, Slack form elements, validation and display.

A company defines its fields in firstresponder.yaml. Each field has a type,
appears on one or more of the declare / update / resolve forms, can be
required, and can be shown only for some incident types or severities.
Values reach FirstResponder through Slack forms or the REST API; both go
through coerce() so they are stored the same way:

    text, textarea, select      -> str
    multi_select                -> list[str]
    number                      -> int or float
    checkbox                    -> bool
    date                        -> "YYYY-MM-DD"
    datetime                    -> ISO 8601 in UTC, e.g. "2026-12-02T15:00:00Z"
    user                        -> Slack user ID
    multi_user                  -> list of Slack user IDs
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from datetime import date, datetime, timezone

FIELD_TYPES = ("text", "textarea", "number", "checkbox", "date", "datetime", "select", "multi_select", "user",
               "multi_user")
FORMS = ("declare", "update", "resolve")
CHOICE_TYPES = ("select", "multi_select")
ACTION = "value"
BLOCK_PREFIX = "cf_"
TEXT_LIMITS = {"text": 200, "textarea": 2000}
_SLACK_USER = re.compile(r"^[UW][A-Z0-9]{2,}$")


class FieldError(ValueError):
    pass


@dataclass(frozen=True)
class FieldDef:
    slug: str
    name: str
    type: str
    forms: tuple[str, ...] = ("declare", "update")
    required_on: tuple[str, ...] = ()
    options: tuple[str, ...] = ()
    description: str = ""
    incident_types: tuple[str, ...] = ()  # empty: every type
    severities: tuple[str, ...] = ()      # empty: every severity
    # Dynamic conditions on earlier fields: ((controller slug, accepted values), ...), all must match.
    when_fields: tuple[tuple[str, tuple], ...] = ()
    show_on_pinned_message: bool = True

    @property
    def block_id(self) -> str:
        return BLOCK_PREFIX + self.slug

    @property
    def conditional(self) -> bool:
        return bool(self.incident_types or self.severities or self.when_fields)

    def applies(self, type_slug: str | None, severity_slug: str | None) -> bool:
        return ((not self.incident_types or type_slug in self.incident_types)
                and (not self.severities or severity_slug in self.severities))

    def required(self, form: str) -> bool:
        return form in self.required_on


CONTROLLER_TYPES = ("select", "multi_select", "checkbox")


def matches(controller: FieldDef, value, accepted: tuple) -> bool:
    """Does a controlling field's value satisfy a show_when condition?"""
    if controller.type == "checkbox":
        return bool(value) in accepted  # unset counts as unticked
    if _empty(value):
        return False
    if controller.type == "multi_select":
        return any(v in accepted for v in value)
    return value in accepted


def active_fields(defs, type_slug: str | None, severity_slug: str | None, values: dict) -> list[FieldDef]:
    """Fields that apply to this incident given its type, severity and current
    field values. Controllers are always defined before the fields that
    depend on them, so one pass in order settles everything; a field whose
    controller is itself inactive is inactive too."""
    by_slug = {f.slug: f for f in defs}
    effective, active = {}, []
    for f in defs:
        on = f.applies(type_slug, severity_slug) and all(
            matches(by_slug[slug], effective.get(slug), accepted) for slug, accepted in f.when_fields)
        effective[f.slug] = values.get(f.slug) if on else None
        if on:
            active.append(f)
    return active


def fields_for(defs, form: str, type_slug: str | None, severity_slug: str | None,
               values: dict | None = None) -> list[FieldDef]:
    """Fields shown on `form` right now."""
    return [f for f in active_fields(defs, type_slug, severity_slug, values or {}) if form in f.forms]


def controllers(defs) -> set[str]:
    """Slugs of fields that other fields depend on (their form inputs must redraw the form)."""
    return {slug for f in defs for slug, _ in f.when_fields}


# ---- values -------------------------------------------------------------------

def _empty(raw) -> bool:
    return raw is None or raw == "" or raw == []


def coerce(f: FieldDef, raw):
    """Check and normalise one value. None means "not set"."""
    if _empty(raw):
        return None
    t = f.type
    if t in ("text", "textarea"):
        if not isinstance(raw, str):
            raise FieldError("must be text")
        raw = raw.strip()
        if len(raw) > TEXT_LIMITS[t]:
            raise FieldError(f"must be at most {TEXT_LIMITS[t]} characters")
        return raw or None
    if t == "number":
        if isinstance(raw, bool):
            raise FieldError("must be a number")
        if isinstance(raw, str):
            try:
                raw = float(raw.strip())
            except ValueError:
                raise FieldError("must be a number") from None
        if not isinstance(raw, (int, float)) or raw != raw or raw in (float("inf"), float("-inf")):
            raise FieldError("must be a number")
        return int(raw) if float(raw).is_integer() and abs(raw) < 2**53 else float(raw)
    if t == "checkbox":
        if not isinstance(raw, bool):
            raise FieldError("must be true or false")
        return raw
    if t == "date":
        try:
            return date.fromisoformat(str(raw)).isoformat()
        except ValueError:
            raise FieldError("must be a date like 2026-12-02") from None
    if t == "datetime":
        if isinstance(raw, (int, float)) and not isinstance(raw, bool):
            parsed = datetime.fromtimestamp(raw, timezone.utc)
        else:
            try:
                parsed = datetime.fromisoformat(str(raw).replace("Z", "+00:00"))
            except ValueError:
                raise FieldError("must be a date and time like 2026-12-02T15:00:00Z") from None
            if parsed.tzinfo is None:
                raise FieldError("must include a time zone, e.g. 2026-12-02T15:00:00Z")
        return parsed.astimezone(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")
    if t == "select":
        if raw not in f.options:
            raise FieldError(f"must be one of: {', '.join(f.options)}")
        return raw
    if t == "multi_select":
        if not isinstance(raw, list) or any(v not in f.options for v in raw):
            raise FieldError(f"must be a list drawn from: {', '.join(f.options)}")
        return [o for o in f.options if o in raw]  # option order, no duplicates
    if t == "user":
        if not isinstance(raw, str) or not _SLACK_USER.match(raw):
            raise FieldError("must be a Slack user ID such as U0123ABCD")
        return raw
    if t == "multi_user":
        if not isinstance(raw, list) or not all(isinstance(u, str) and _SLACK_USER.match(u) for u in raw):
            raise FieldError("must be a list of Slack user IDs")
        return list(dict.fromkeys(raw))
    raise FieldError(f"unknown field type {t}")


def validate(defs, form: str, type_slug: str | None, severity_slug: str | None, submitted: dict,
             current: dict | None = None, *, reject_unknown: bool = True) -> tuple[dict, dict]:
    """Check values submitted on one form.

    Returns (changes, errors). changes maps slug -> new value (None clears it)
    for fields on this form. Required fields must have a value once the
    changes are applied to `current`. errors maps slug -> message."""
    current = current or {}
    known = {f.slug for f in defs}
    on_this_form = {f.slug: f for f in defs if form in f.forms}

    # 1. Read every submitted value we can, so visibility uses the answers just given.
    coerced, bad = {}, {}
    for slug, raw in submitted.items():
        f = on_this_form.get(slug)
        if f is None:
            continue
        try:
            coerced[slug] = coerce(f, raw)
        except FieldError as exc:
            bad[slug] = f"{f.name} {exc}"
    visible = {f.slug: f for f in fields_for(defs, form, type_slug, severity_slug, apply(current, coerced))}

    # 2. Keep values only for fields that are showing; hidden ones are ignored.
    changes, errors = {}, {}
    for slug, raw in submitted.items():
        if slug not in on_this_form:
            if reject_unknown:
                errors[slug] = "is not a field" if slug not in known else f"is not on the {form} form"
        elif slug not in visible:
            if reject_unknown and not _empty(raw) and raw is not False:
                errors[slug] = f"is not on the {form} form for this incident (its show_when conditions are not met)"
        elif slug in bad:
            errors[slug] = bad[slug]
        else:
            changes[slug] = coerced[slug]

    # 3. Required fields that are showing must end up with a value.
    final = apply(current, changes)
    for slug, f in visible.items():
        if slug not in errors and f.required(form) and _empty(final.get(slug)):
            errors[slug] = f"{f.name} is required"
    return changes, errors


def apply(current: dict, changes: dict) -> dict:
    merged = dict(current or {})
    for slug, value in changes.items():
        if value is None:
            merged.pop(slug, None)
        else:
            merged[slug] = value
    return merged


def diff(defs, before: dict, after: dict) -> list[tuple[FieldDef, object, object]]:
    return [(f, before.get(f.slug), after.get(f.slug)) for f in defs if before.get(f.slug) != after.get(f.slug)]


# ---- Slack ----------------------------------------------------------------------

def _plain(text: str) -> dict:
    return {"type": "plain_text", "text": text}


def _opt(value: str) -> dict:
    return {"text": _plain(value[:75]), "value": value}


def element(f: FieldDef, value) -> dict:
    t = f.type
    if t in ("text", "textarea"):
        el = {"type": "plain_text_input", "multiline": t == "textarea", "max_length": TEXT_LIMITS[t]}
        if value:
            el["initial_value"] = str(value)
    elif t == "number":
        el = {"type": "number_input", "is_decimal_allowed": True}
        if value is not None:
            el["initial_value"] = str(value)
    elif t == "checkbox":
        yes = {"text": _plain("Yes"), "value": "yes"}
        el = {"type": "checkboxes", "options": [yes]}
        if value:
            el["initial_options"] = [yes]
    elif t == "date":
        el = {"type": "datepicker"}
        if value:
            el["initial_date"] = value
    elif t == "datetime":
        el = {"type": "datetimepicker"}
        if value:
            el["initial_date_time"] = int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    elif t == "select":
        el = {"type": "static_select", "options": [_opt(o) for o in f.options]}
        if value in f.options:
            el["initial_option"] = _opt(value)
    elif t == "multi_select":
        el = {"type": "multi_static_select", "options": [_opt(o) for o in f.options]}
        chosen = [_opt(o) for o in f.options if o in (value or [])]
        if chosen:
            el["initial_options"] = chosen
    elif t == "user":
        el = {"type": "users_select"}
        if value:
            el["initial_user"] = value
    elif t == "multi_user":
        el = {"type": "multi_users_select"}
        if value:
            el["initial_users"] = list(value)
    else:
        raise FieldError(f"unknown field type {t}")
    el["action_id"] = ACTION
    return el


def input_block(f: FieldDef, form: str, value, *, redraws: bool = False) -> dict:
    """redraws: other fields depend on this one, so changing it re-renders the form."""
    block = {"type": "input", "block_id": f.block_id, "label": _plain(f.name[:2000]),
             "element": element(f, value), "optional": not f.required(form)}
    if f.description:
        block["hint"] = _plain(f.description[:2000])
    if redraws:
        block["dispatch_action"] = True
    return block


def state_values(defs, form: str, state: dict) -> dict:
    """Best-effort values currently entered on an open form (for redrawing it).
    Unreadable entries are skipped; full validation happens on submit."""
    out = {}
    for f in defs:
        if form not in f.forms or f.block_id not in state:
            continue
        try:
            value = coerce(f, read_slack(f, state))
        except FieldError:
            continue
        if value is not None:
            out[f.slug] = value
    return out


def read_slack(f: FieldDef, state: dict):
    """The raw value of one field from a submitted Slack form (view.state.values)."""
    s = (state.get(f.block_id) or {}).get(ACTION) or {}
    t = f.type
    if t in ("text", "textarea", "number"):
        return s.get("value")
    if t == "checkbox":
        return bool(s.get("selected_options"))
    if t == "date":
        return s.get("selected_date")
    if t == "datetime":
        return s.get("selected_date_time")
    if t == "select":
        return (s.get("selected_option") or {}).get("value")
    if t == "multi_select":
        return [o["value"] for o in s.get("selected_options") or []]
    if t == "user":
        return s.get("selected_user")
    if t == "multi_user":
        return s.get("selected_users") or []
    return None


def validate_slack(defs, form: str, type_slug, severity_slug, state: dict, current: dict | None = None):
    """Like validate(), for a submitted Slack form. Errors are keyed by block ID.
    Only fields that were on the form are read; anything hidden is ignored."""
    submitted = {f.slug: read_slack(f, state) for f in defs if form in f.forms and f.block_id in state}
    changes, errors = validate(defs, form, type_slug, severity_slug, submitted, current, reject_unknown=False)
    return changes, {BLOCK_PREFIX + slug: msg for slug, msg in errors.items()}


# ---- display --------------------------------------------------------------------

def display(f: FieldDef, value, *, escape, mention, slack_date) -> str:
    if _empty(value):
        return "_not set_"
    t = f.type
    if t == "checkbox":
        return "Yes" if value else "No"
    if t == "datetime":
        return slack_date(datetime.fromisoformat(value.replace("Z", "+00:00")))
    if t == "user":
        return mention(value)
    if t == "multi_user":
        return ", ".join(mention(u) for u in value)
    if t == "multi_select":
        return ", ".join(escape(v) for v in value)
    return escape(str(value))


def plain(value) -> str:
    """A short, unformatted rendering for change summaries."""
    if _empty(value):
        return "not set"
    if isinstance(value, bool):
        return "Yes" if value else "No"
    if isinstance(value, list):
        return ", ".join(str(v) for v in value)
    return str(value)
