"""Custom forms: named sets of custom fields that people fill in at any point
of an incident (a breach assessment, a materiality decision, a handover).

- Opened from the pinned card's menu, `/ir form <id>`, or a request: a
  workflow step (`incident.request_form`) or a person asks someone to fill
  one in, optionally by a due time, with a "Fill in" button.
- Submitting saves the answers to the incident's custom fields (so they show
  on the card, the web UI, the retrospective and to workflows), records the
  submission, adds a timeline entry, posts the answers in the channel if the
  form says so, and publishes `form.submitted`.
- Field conditions work as on the lifecycle forms: a field shows only for the
  types, severities and answers it is set up for.
"""

from __future__ import annotations

import json
import logging
from datetime import datetime

from . import events, fields, messages
from .service import IncidentError

log = logging.getLogger(__name__)

VIEW = "fr_form_view"
OPEN = "fr_form_open"           # button value: "<incident id>:<form id>[:<request id>]"
FORM_PREFIX = "fr_form_"


def _plain(text):
    return {"type": "plain_text", "text": text, "emoji": True}


def _section(text):
    return {"type": "section", "text": {"type": "mrkdwn", "text": messages.clip(text)}}


def _context(text):
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": messages.clip(text)}]}


def open_button(inc_id: int, form_id: str, request_id: int | None = None, text: str = "Fill in",
                style: str | None = "primary") -> dict:
    value = f"{inc_id}:{form_id}" + (f":{request_id}" if request_id else "")
    b = {"type": "button", "action_id": OPEN, "value": value, "text": _plain(text)}
    if style:
        b["style"] = style
    return b


def parse_open_value(value: str) -> tuple[int, str, int | None]:
    parts = (value or "").split(":")
    if len(parts) < 2:
        raise ValueError(value)
    return int(parts[0]), parts[1], int(parts[2]) if len(parts) > 2 and parts[2] else None


def section_blocks(layout_sections, defs: list, make_block) -> list[dict]:
    """Field blocks grouped under section headers. Fields not named in any section come last."""
    by_slug = {f.slug: f for f in defs}
    placed, out = set(), []
    for title, slugs in layout_sections:
        group = [by_slug[s] for s in slugs if s in by_slug]
        if not group:
            continue
        if title:
            out.append({"type": "header", "text": _plain(title[:150])})
        out += [make_block(f) for f in group]
        placed.update(f.slug for f in group)
    rest = [f for f in defs if f.slug not in placed]
    if rest and out and layout_sections and any(t for t, _ in layout_sections):
        out.append({"type": "divider"})
    return out + [make_block(f) for f in rest]


class FormsFlow:
    def __init__(self, service):
        self.service = service

    @property
    def config(self):
        return self.service.config

    @property
    def repo(self):
        return self.service.repo

    def _incident(self, incident_id: int):
        inc = self.repo.get(incident_id)
        if inc is None:
            raise IncidentError("That incident no longer exists.")
        return inc

    def _form(self, form_id: str, inc):
        form = self.config.form(form_id)
        if form is None:
            raise IncidentError(f"There is no form called {form_id!r}.")
        if not form.applies(inc):
            raise IncidentError(f"*{messages.escape(form.title)}* does not apply to {self.service.identifier(inc)} "
                                "(its type, severity or state).")
        return form

    def applicable(self, inc) -> list:
        return [f for f in self.config.forms if f.applies(inc)]

    def visible_fields(self, form, inc, answers: dict) -> list:
        """The form's fields that apply now, in the form's order (field conditions included)."""
        defs = self.config.custom_fields
        values = fields.apply(inc.custom_fields or {}, answers)
        active = {f.slug for f in fields.active_fields(defs, inc.type_slug, inc.severity_slug, values)}
        by_slug = {f.slug: f for f in defs}
        return [by_slug[s] for s in form.fields if s in active]

    # ---- the form -----------------------------------------------------------------------

    def build_view(self, form_id: str, incident_id: int, request_id: int | None = None,
                   answers: dict | None = None) -> dict:
        inc = self._incident(incident_id)
        form = self._form(form_id, inc)
        current = dict(inc.custom_fields or {})
        prefill = fields.apply(current, answers or {})
        visible = self.visible_fields(form, inc, answers or {})
        redraw = fields.controllers(self.config.custom_fields)

        def block(f):
            b = fields.input_block(f, "form:" + form.id, prefill.get(f.slug), redraws=f.slug in redraw)
            b["optional"] = f.slug not in form.required
            return b

        blocks = []
        if form.description:
            blocks.append(_section(messages.escape(form.description)))
        blocks += section_blocks(form.sections, visible, block)
        blocks.append(_context(f"{self.service.identifier(inc)}: {messages.escape(inc.name)}. "
                               "Answers are saved to the incident and added to its timeline."))
        meta = json.dumps({"incident": inc.id, "form": form.id, "request": request_id})
        return {"type": "modal", "callback_id": VIEW, "private_metadata": meta, "title": _plain(form.title[:24]),
                "submit": _plain(form.submit_label), "close": _plain("Cancel"), "blocks": blocks}

    def redraw(self, view: dict) -> dict | None:
        """A controlling field changed on an open form: the same form with the fields that apply now."""
        meta = json.loads(view.get("private_metadata") or "{}")
        inc = self.repo.get(int(meta.get("incident", 0)))
        form = self.config.form(str(meta.get("form", "")))
        if inc is None or form is None:
            return None
        answers = self._read(form, inc, view.get("state", {}).get("values", {}), lenient=True)
        return self.build_view(form.id, inc.id, meta.get("request"), answers)

    def _read(self, form, inc, state: dict, *, lenient: bool = False):
        out = {}
        by_slug = {f.slug: f for f in self.config.custom_fields}
        for slug in form.fields:
            f = by_slug[slug]
            if f.block_id not in state:
                continue
            try:
                out[slug] = fields.coerce(f, fields.read_slack(f, state))
            except fields.FieldError:
                if not lenient:
                    raise
        return out

    def check(self, form_id: str, incident_id: int, submitted: dict) -> tuple[dict, dict]:
        """(changes, errors by field slug) for answers to a form; submitted values are raw."""
        inc = self._incident(incident_id)
        form = self._form(form_id, inc)
        by_slug = {f.slug: f for f in self.config.custom_fields}
        unknown = set(submitted) - set(form.fields)
        if unknown:
            return {}, {slug: "is not a field of this form" for slug in sorted(unknown)}
        changes, errors = {}, {}
        for slug, raw in submitted.items():
            try:
                changes[slug] = fields.coerce(by_slug[slug], raw)
            except fields.FieldError as exc:
                errors[slug] = str(exc)
        visible = {f.slug for f in self.visible_fields(form, inc, changes)}
        for slug in form.required:
            value = changes[slug] if slug in changes else (inc.custom_fields or {}).get(slug)
            if slug in visible and value in (None, "", []):
                errors[slug] = "is required"
        # answers to fields that are hidden now (their condition no longer holds) are dropped
        return {k: v for k, v in changes.items() if k in visible}, errors

    def check_slack(self, view: dict) -> tuple[dict, dict, dict]:
        meta = json.loads(view.get("private_metadata") or "{}")
        state = view.get("state", {}).get("values", {})
        form = self.config.form(str(meta.get("form", "")))
        inc_id = int(meta.get("incident", 0))
        if form is None:
            raise IncidentError("That form no longer exists.")
        by_slug = {f.slug: f for f in self.config.custom_fields}
        raw = {slug: fields.read_slack(by_slug[slug], state) for slug in form.fields
               if by_slug[slug].block_id in state}
        changes, errors = self.check(form.id, inc_id, raw)
        return meta, changes, {fields.BLOCK_PREFIX + slug: msg for slug, msg in errors.items()}

    # ---- submitting ---------------------------------------------------------------------

    def submit(self, form_id: str, incident_id: int, user_id: str, changes: dict,
               request_id: int | None = None):
        """changes: validated values (from check)."""
        inc = self._incident(incident_id)
        form = self._form(form_id, inc)
        now = self.service.clock()
        merged, diffs = self.service._apply_fields(inc, changes)
        if diffs:
            inc = self.repo.update(inc.id, custom_fields=merged)
        by_slug = {f.slug: f for f in self.config.custom_fields}
        shown = [(by_slug[s], changes[s]) for s in form.fields if s in changes]
        summary = "; ".join(f"{f.name}: {fields.plain(v)}" for f, v in shown) or "no answers"
        self.repo.add_event(inc.id, "form", user_id, f"{form.title} submitted. {summary}"[:3000], now)
        sub = self.repo.add_form_submission(incident_id=inc.id, form_id=form.id, user_id=user_id,
                                            answers=changes, request_id=request_id, submitted_at=now)
        if request_id is None:  # a submission fulfils any open request for the same form
            open_req = next((r for r in self.repo.form_requests(inc.id, open_only=True) if r.form_id == form.id), None)
            request_id = open_req.id if open_req else None
        if request_id is not None:
            self._fulfil(inc, form, request_id, user_id, now)
        if form.post_to_channel and inc.channel_id:
            self.service._post(inc.channel_id, f"{form.title} submitted for {self.service.identifier(inc)}",
                               self._answers_blocks(form, shown, user_id))
        self.service._refresh_kickoff(inc)
        self.service._publish_field_changes(inc, user_id, diffs)
        self.service._publish(events.FORM_SUBMITTED, inc, user_id, {
            "form": form.id, "title": form.title, "submission_id": sub.id, "request_id": request_id,
            "answers": changes})
        return sub

    def _answers_blocks(self, form, shown, user_id: str) -> list[dict]:
        pairs = [{"type": "mrkdwn", "text": messages.clip(
            f"*{messages.escape(f.name)}*\n" + fields.display(f, v, escape=messages.escape, mention=messages.mention,
                                                              slack_date=messages.slack_date), 2000)}
                 for f, v in shown]
        blocks = [_section(f":clipboard: *{messages.escape(form.title)}* submitted by {messages.mention(user_id)}")]
        blocks += [{"type": "section", "fields": pairs[i:i + 10]} for i in range(0, len(pairs), 10)]
        return blocks or [_section("No answers.")]

    def _fulfil(self, inc, form, request_id: int, user_id: str, now: datetime) -> None:
        req = self.repo.form_request(request_id)
        if req is None or req.fulfilled_at is not None:
            return
        self.repo.update_form_request(req.id, fulfilled_at=now, fulfilled_by=user_id)
        if req.message_ts and inc.channel_id:
            text = f":white_check_mark: *{messages.escape(form.title)}* submitted by {messages.mention(user_id)}."
            try:
                self.service.slack.chat_update(channel=inc.channel_id, ts=req.message_ts, text=text,
                                               blocks=[_section(text)])
            except Exception as exc:
                log.info("Could not update the form request message: %s", exc)

    # ---- requests ---------------------------------------------------------------------------

    def resolve_assignee(self, inc, assignee: str | None) -> str | None:
        """'lead', 'role:<slug>' or a Slack user ID."""
        if not assignee:
            return None
        if assignee == "lead":
            return inc.lead_id
        if assignee.startswith("role:"):
            return self.repo.roles(inc.id).get(assignee[5:])
        return assignee

    def request(self, form_id: str, incident_id: int, *, requested_by: str, assignee: str | None = None,
                due_at: datetime | None = None, note: str = ""):
        inc = self._incident(incident_id)
        form = self._form(form_id, inc)
        who = self.resolve_assignee(inc, assignee)
        now = self.service.clock()
        req = self.repo.add_form_request(incident_id=inc.id, form_id=form.id, assignee=who, requested_by=requested_by,
                                         note=note[:500], due_at=due_at.astimezone(now.tzinfo) if due_at else None,
                                         created_at=now)
        target = messages.mention(who) if who else "Someone"
        by = f" by {messages.slack_date(due_at)}" if due_at else ""
        text = f"{target}, please fill in {form.title}{' by the due time' if due_at else ''}."
        blocks = [_section(f":clipboard: {target}, please fill in *{messages.escape(form.title)}*{by}."
                           + (f"\n{messages.escape(note)}" if note else "")),
                  {"type": "actions", "elements": [open_button(inc.id, form.id, req.id)]}]
        if form.description:
            blocks.append(_context(messages.escape(form.description)))
        if inc.channel_id:
            try:
                ts = self.service.slack.chat_postMessage(channel=inc.channel_id, text=text, blocks=blocks).get("ts")
                req = self.repo.update_form_request(req.id, message_ts=ts)
            except Exception as exc:
                log.warning("Could not post the form request: %s", exc)
        self.repo.add_event(inc.id, "form", requested_by, f"{form.title} requested"
                            + (f" from {messages.mention(who)}" if who else ""), now)
        self.service._publish(events.FORM_REQUESTED, inc, requested_by, {
            "form": form.id, "title": form.title, "request_id": req.id, "assignee": who,
            "due_at": events._iso(due_at)})
        return req

    def menu(self, incident_id: int) -> tuple[str, list[dict]]:
        """The ephemeral list of forms that apply to an incident, each with a button."""
        inc = self._incident(incident_id)
        forms = self.applicable(inc)
        if not forms:
            return "No forms apply to this incident.", []
        done = {s.form_id for s in self.repo.form_submissions(inc.id)}
        blocks = [_section(f":clipboard: *Forms for {self.service.identifier(inc)}*")]
        for form in forms:
            mark = "  :white_check_mark: submitted" if form.id in done else ""
            blocks.append({"type": "section", "text": {"type": "mrkdwn", "text": messages.clip(
                f"*{messages.escape(form.title)}*{mark}\n{messages.escape(form.description)[:200]}")},
                "accessory": open_button(inc.id, form.id, text="Fill in again" if mark else "Fill in",
                                         style=None if mark else "primary")})
        return "Forms for this incident", blocks

    def tick(self) -> list[int]:
        """One reminder when a requested form is overdue (called by the scheduler)."""
        now, reminded = self.service.clock(), []
        for req in self.repo.form_requests(open_only=True):
            if req.reminded_at is not None or req.due_at is None or now < req.due_at:
                continue
            inc = self.repo.get(req.incident_id)
            form = self.config.form(req.form_id)
            if inc is not None and form is not None and inc.channel_id:
                who = messages.mention(req.assignee) if req.assignee else "Someone"
                self.service._post(inc.channel_id, f":hourglass: {who}, *{messages.escape(form.title)}* is overdue.",
                                   [_section(f":hourglass: {who}, *{messages.escape(form.title)}* is overdue."),
                                    {"type": "actions", "elements": [open_button(inc.id, form.id, req.id)]}])
            self.repo.update_form_request(req.id, reminded_at=now)
            reminded.append(req.id)
        return reminded
