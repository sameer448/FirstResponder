"""Route /ir subcommands and form submissions to the incident service.
Kept free of Slack Bolt so it can be tested with fakes; slack_app.py wires it up."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timedelta
from typing import Callable

from . import fields, forms, messages
from .config import Config
from .service import IncidentError, IncidentService

log = logging.getLogger(__name__)

IN_CHANNEL = {"update", "lead", "roles", "note", "timeline", "resolve", "run", "task", "tasks"}
SUBCOMMANDS = IN_CHANNEL | {"new", "declare", "help"}
_MENTION = re.compile(r"<@([UW][A-Z0-9]+)(?:\|[^>]*)?>")


def parse_command(text: str) -> tuple[str, str]:
    """('update', '') for '/ir update'; ('new', 'security') for '/ir security'."""
    parts = (text or "").strip().split(maxsplit=1)
    first = parts[0].lower() if parts else ""
    rest = parts[1].strip() if len(parts) > 1 else ""
    if first in SUBCOMMANDS:
        return ("new" if first == "declare" else first), rest
    return "new", (text or "").strip()


def handle_command(payload: dict, *, client, respond: Callable[[str], None], service: IncidentService,
                   config: Config, now: datetime, engine=None) -> None:
    sub, rest = parse_command(payload.get("text", ""))
    user, channel = payload["user_id"], payload.get("channel_id", "")
    cmd = config.slash_command

    if sub == "help":
        respond(messages.help_text(cmd))
        return
    if sub == "new":
        view = forms.build_declare(config, type_slug=forms.pick_type(config, rest),
                                   next_update_default=now + timedelta(minutes=config.default_next_update_minutes))
        client.views_open(trigger_id=payload["trigger_id"], view=view)
        return

    inc = service.repo.by_channel(channel)
    if inc is None:
        respond(f"`{cmd} {sub}` only works inside an incident channel.")
        return
    try:
        if sub == "timeline":
            respond(service.timeline(inc.id))
        elif sub == "note":
            if not rest:
                respond(f"Add the note text: `{cmd} note Blocked the sender domain`")
                return
            service.add_note(inc.id, rest, user)
            respond("Added to the timeline.")
        elif sub == "run":
            respond(_run_workflow(engine, inc, rest, user, cmd))
        elif sub == "tasks":
            client.views_open(trigger_id=payload["trigger_id"], view=_form_for("tasks", inc, service, config, now))
        elif sub == "task":
            match = _MENTION.search(rest)
            title = _MENTION.sub("", rest).strip()
            if not title:
                respond(f"Add the task text: `{cmd} task Rotate the leaked key @alex` (the mention is optional)")
                return
            service.add_task(inc.id, title, user, assignee=match.group(1) if match else None)
        elif not inc.is_open:
            respond(f"{service.identifier(inc)} is already resolved.")
        elif sub in ("update", "resolve", "roles"):
            client.views_open(trigger_id=payload["trigger_id"], view=_form_for(sub, inc, service, config, now))
        elif sub == "lead":
            match = _MENTION.search(rest)
            if rest and not match:
                respond(f"Mention the new lead, e.g. `{cmd} lead @alex`, or run `{cmd} lead` to take it yourself.")
                return
            service.set_lead(inc.id, match.group(1) if match else user, user)
    except IncidentError as exc:
        respond(str(exc))


def _run_workflow(engine, inc, name: str, user: str, cmd: str) -> str:
    """'/ir run' lists the manual workflows; '/ir run <id>' runs one on this incident."""
    manual = engine.manual_workflows() if engine else []
    if not name:
        if not manual:
            return "No manual workflows are set up. Add one with `triggers: [manual]` in the workflows folder."
        lines = [f"Run one with `{cmd} run <id>`:"]
        lines += [f"• `{w.id}`: {messages.escape(w.name)}" for w in manual]
        return "\n".join(lines)
    return engine.run_manual(name.split()[0], inc.id, user)


def _form_for(kind: str, inc, service: IncidentService, config: Config, now: datetime) -> dict:
    if kind == "update":
        return forms.build_update(config, inc, next_update_default=_next_default(inc, config, now))
    if kind == "roles":
        return forms.build_roles(config, inc, service.roles(inc.id))
    if kind == "note":
        return forms.build_note(inc)
    if kind == "tasks":
        return forms.build_tasks(inc, service.repo.tasks(inc.id), service.identifier(inc))
    return forms.build_resolve(config, inc)


def handle_form_change(view: dict, *, client, service: IncidentService, config: Config, now: datetime) -> None:
    """Type or severity changed on an open form: re-render it so conditional
    custom fields appear or disappear. Slack keeps what was already typed."""
    values = view.get("state", {}).get("values", {})
    callback = view.get("callback_id")
    defs = config.custom_fields
    if callback == forms.DECLARE:
        new = forms.build_declare(config, type_slug=forms.selected(values, forms.B_TYPE),
                                  severity_slug=forms.selected(values, forms.B_SEVERITY),
                                  next_update_default=now + timedelta(minutes=config.default_next_update_minutes),
                                  answers=fields.state_values(defs, "declare", values))
    elif callback in (forms.UPDATE, forms.RESOLVE):
        inc = service.repo.get(int(view["private_metadata"]))
        if inc is None:
            return
        form = "update" if callback == forms.UPDATE else "resolve"
        answers = fields.apply(inc.custom_fields or {}, fields.state_values(defs, form, values))
        if callback == forms.UPDATE:
            new = forms.build_update(config, inc, next_update_default=_next_default(inc, config, now),
                                     severity_slug=forms.selected(values, forms.B_SEVERITY), answers=answers)
        else:
            new = forms.build_resolve(config, inc, answers=answers)
    else:
        return
    client.views_update(view_id=view["id"], hash=view.get("hash"), view=new)


def _due(day: str | None, config: Config) -> datetime | None:
    """A due date picked in Slack means 17:00 that day, in the configured time zone."""
    if not day:
        return None
    return datetime.fromisoformat(day).replace(hour=17, tzinfo=config.tz)


def _next_default(inc, config: Config, now: datetime) -> datetime:
    if inc.next_update_at and inc.next_update_at > now:
        return inc.next_update_at
    return now + timedelta(minutes=config.default_next_update_minutes)


BUTTONS = {
    messages.BTN_UPDATE: "update", messages.BTN_ROLES: "roles", messages.BTN_NOTE: "note",
    messages.BTN_TIMELINE: "timeline", messages.BTN_RESOLVE: "resolve", messages.BTN_TASKS: "tasks",
}
OVERFLOW = {"timeline": "timeline", "tasks": "tasks"}


def handle_button(action_id: str, value: str, *, user_id: str, channel_id: str, trigger_id: str, client,
                  service: IncidentService, config: Config, now: datetime) -> None:
    """A click on one of the buttons on the pinned incident message. For the
    overflow menu, value is "<kind>:<incident id>"."""
    if action_id == messages.BTN_LINK:
        return  # a link button: Slack opens the URL, nothing to do here
    if action_id == messages.BTN_MORE:
        item, _, value = (value or "").partition(":")
        if item == "link":
            return
        kind = OVERFLOW.get(item)
    else:
        kind = BUTTONS.get(action_id)

    def tell(text: str) -> None:
        client.chat_postEphemeral(channel=channel_id, user=user_id, text=text)

    try:
        inc = service.repo.get(int(value))
    except ValueError:
        inc = None
    if kind is None or inc is None or inc.channel_id != channel_id:
        tell("That button does not belong to an incident in this channel.")
        return
    if kind == "timeline":
        tell(service.timeline(inc.id))
        return
    if not inc.is_open and kind not in ("note", "tasks"):
        tell(f"{service.identifier(inc)} is already resolved.")
        return
    client.views_open(trigger_id=trigger_id, view=_form_for(kind, inc, service, config, now))


def handle_submission(callback_id: str, view: dict, user_id: str, *, service: IncidentService, config: Config,
                      now: datetime, ack: Callable[..., None], notify: Callable[[str], None]) -> None:
    """Validate, ack (with form errors if any), then do the slow work."""
    values = view["state"]["values"]
    try:
        if callback_id == forms.DECLARE:
            decl, errors = forms.parse_declare(values, config, now)
            if errors:
                ack(response_action="errors", errors=errors)
                return
            ack()
            service.declare(decl, user_id)
        elif callback_id in (forms.UPDATE, forms.RESOLVE):
            inc = service.repo.get(int(view["private_metadata"]))
            if inc is None:
                ack()
                notify("That incident no longer exists.")
                return
            if callback_id == forms.UPDATE:
                upd, errors = forms.parse_update(values, config, now, inc)
            else:
                resolution, changes, errors = forms.parse_resolve(values, config, inc)
            if errors:
                ack(response_action="errors", errors=errors)
                return
            ack()
            if callback_id == forms.UPDATE:
                service.post_update(inc.id, upd, user_id)
            else:
                service.resolve(inc.id, resolution, user_id, changes)
        elif callback_id == forms.ROLES:
            roles, errors = forms.parse_roles(values, config)
            if errors:
                ack(response_action="errors", errors=errors)
                return
            ack()
            service.assign_roles(int(view["private_metadata"]), roles, user_id)
        elif callback_id == forms.TASKS:
            form = forms.parse_tasks(values, view.get("private_metadata", ""))
            ack()
            service.set_tasks_done(form.incident_id, set(form.done), set(form.shown), user_id)
            if form.title:
                service.add_task(form.incident_id, form.title, user_id, assignee=form.assignee,
                                 due_at=_due(form.due, config))
        elif callback_id == forms.NOTE:
            text, errors = forms.parse_note(values)
            if errors:
                ack(response_action="errors", errors=errors)
                return
            ack()
            service.add_note(int(view["private_metadata"]), text, user_id)
        else:
            ack()
    except IncidentError as exc:
        notify(str(exc))
    except Exception:
        log.exception("Handling %s failed", callback_id)
        notify("Something went wrong handling that form. The details are in the FirstResponder log.")
