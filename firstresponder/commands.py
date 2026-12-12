"""Route /ir subcommands and form submissions to the incident service.
Kept free of Slack Bolt so it can be tested with fakes; slack_app.py wires it up."""

from __future__ import annotations

import dataclasses
import logging
import re
from datetime import datetime, timedelta
from typing import Callable

from . import fields, forms, messages
from .config import Config
from .service import IncidentError, IncidentService

log = logging.getLogger(__name__)
RETRO_SKIP_VIEW, RETRO_ANSWER_VIEW, RETRO_FOLLOW_UPS_VIEW = (
    "fr_retro_skip_view", "fr_retro_answer_view", "fr_retro_followups_view")
FORM_VIEW = "fr_form_view"

IN_CHANNEL = {"update", "lead", "roles", "note", "timeline", "resolve", "run", "task", "tasks", "retro", "summary",
              "form", "runbook", "runbooks"}
SUBCOMMANDS = IN_CHANNEL | {"new", "declare", "drill", "help"}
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
    if sub in ("new", "drill"):
        view = forms.build_declare(config, type_slug=forms.pick_type(config, rest),
                                   next_update_default=now + timedelta(minutes=config.default_next_update_minutes),
                                   drill=sub == "drill")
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
        elif sub == "form":
            if service.forms is None:
                respond("Forms are not set up.")
            elif rest:
                client.views_open(trigger_id=payload["trigger_id"],
                                  view=service.forms.build_view(rest.split()[0], inc.id))
            else:
                text, blocks = service.forms.menu(inc.id)
                client.chat_postEphemeral(channel=channel, user=user, text=text, blocks=blocks or None)
        elif sub in ("runbook", "runbooks"):
            if service.runbooks is None:
                respond("Runbooks are not set up.")
            elif rest:
                tasks = service.runbooks.attach(inc.id, rest.split()[0].lower(), user)
                respond(f"Attached: {len(tasks)} steps added as tasks.")
            else:
                respond(service.runbooks.menu_text(inc))
        elif sub == "summary":
            respond(catch_up(service, inc))
        elif sub == "retro":
            view = retro_command(service, inc, user)
            if isinstance(view, dict):
                client.views_open(trigger_id=payload["trigger_id"], view=view)
            else:
                respond(view)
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
    if callback == FORM_VIEW:
        new = service.forms.redraw(view) if service.forms else None
        if new is not None:
            client.views_update(view_id=view["id"], hash=view.get("hash"), view=new)
        return
    if callback == forms.DECLARE:
        new = forms.build_declare(config, type_slug=forms.selected(values, forms.B_TYPE),
                                  severity_slug=forms.selected(values, forms.B_SEVERITY),
                                  next_update_default=now + timedelta(minutes=config.default_next_update_minutes),
                                  answers=fields.state_values(defs, "declare", values),
                                  drill=view.get("private_metadata") == "drill")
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
OVERFLOW = {"timeline": "timeline", "tasks": "tasks", "catchup": "catchup", "forms": "forms"}


def handle_form_action(value: str, *, user_id: str, channel_id: str, trigger_id: str, client,
                       service: IncidentService) -> None:
    """The "Fill in" buttons on form requests and the forms menu."""
    from .customforms import parse_open_value

    try:
        inc_id, form_id, request_id = parse_open_value(value)
        client.views_open(trigger_id=trigger_id, view=service.forms.build_view(form_id, inc_id, request_id))
    except ValueError:
        return
    except IncidentError as exc:
        client.chat_postEphemeral(channel=channel_id, user=user_id, text=str(exc))


def catch_up(service: IncidentService, inc) -> str:
    """An AI catch-up for the person who asked (ephemeral)."""
    from .ai import AiError
    from .events import incident_dict

    if service.assistant is None:
        return "AI assistance is not set up."
    try:
        text = service.assistant.catch_up(inc, incident_dict(inc, service.config, service.repo.roles(inc.id)),
                                          service.repo.events(inc.id))
    except AiError as exc:
        return str(exc)
    return (f":sparkles: *Catch-up on {service.identifier(inc)}*\n{messages.escape(text)}\n"
            "_Drafted by AI from the timeline; check the timeline before acting on it._")


def retro_command(service: IncidentService, inc, user: str):
    """`/ir retro`: start the retrospective, or open your answers; returns a view or a message."""
    flow = service.retros
    if flow is None:
        return "Retrospectives are not set up."
    retro = service.repo.retro_for(inc.id)
    if inc.is_open:
        return "Resolve the incident first; the retrospective starts after that."
    if retro is None or retro.status == "offered":
        flow.start(inc.id, user)
        return "Retrospective started. Add your answers with the button on the card."
    if retro.status == "collecting":
        return flow.answer_form(retro.id, user)
    return f"The retrospective for {service.identifier(inc)} is {retro.status}."


def handle_retro_action(action_id: str, value: str, *, user_id: str, channel_id: str, trigger_id: str, client,
                        service: IncidentService) -> None:
    """Buttons on the retrospective messages."""
    from . import retros as r

    flow = service.retros

    def tell(text: str) -> None:
        client.chat_postEphemeral(channel=channel_id, user=user_id, text=text)

    try:
        ref = int(value)
    except ValueError:
        return
    try:
        if action_id == r.START:
            flow.start(ref, user_id)
        elif action_id == r.SKIP:
            client.views_open(trigger_id=trigger_id, view=r._modal(
                r.SKIP_VIEW, "No retrospective", "Save",
                [r._input("reason", "Why is no retrospective needed?", optional=False, max_length=300,
                          hint="Kept on the timeline, e.g. duplicate of IR-11, or a known false positive.")], ref))
        elif action_id == r.ANSWER:
            client.views_open(trigger_id=trigger_id, view=flow.answer_form(ref, user_id))
        elif action_id == r.FINISH:
            flow.finish(ref, user_id)
        elif action_id == r.FOLLOW_UPS:
            client.views_open(trigger_id=trigger_id, view=flow.follow_ups_form(ref, user_id))
        elif action_id == r.CLOSE:
            flow.complete(ref, user_id, [])
    except IncidentError as exc:
        tell(str(exc))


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
    if kind == "catchup":
        tell(catch_up(service, inc))
        return
    if kind == "forms":
        text, blocks = service.forms.menu(inc.id)
        client.chat_postEphemeral(channel=channel_id, user=user_id, text=text, blocks=blocks or None)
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
            if view.get("private_metadata") == "drill":
                decl = dataclasses.replace(decl, drill=True)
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
        elif callback_id == FORM_VIEW:
            meta, changes, errors = service.forms.check_slack(view)
            if errors:
                ack(response_action="errors", errors=errors)
                return
            ack()
            service.forms.submit(meta["form"], int(meta["incident"]), user_id, changes, meta.get("request"))
        elif callback_id in (RETRO_SKIP_VIEW, RETRO_ANSWER_VIEW, RETRO_FOLLOW_UPS_VIEW):
            from . import retros as r

            ref = int(view["private_metadata"])
            if callback_id == RETRO_SKIP_VIEW:
                reason = r._text(values, "reason").strip()
                if not reason:
                    ack(response_action="errors", errors={"reason": "Say briefly why."})
                    return
                ack()
                service.retros.skip(ref, user_id, reason)
            elif callback_id == RETRO_ANSWER_VIEW:
                if not any(r._text(values, f"q_{q.slug}").strip() for q in config.retrospectives.questions):
                    first = f"q_{config.retrospectives.questions[0].slug}"
                    ack(response_action="errors", errors={first: "Answer at least one question."})
                    return
                ack()
                service.retros.answer(ref, user_id, values)
            else:
                ack()
                titles = r._text(values, "follow_ups").splitlines()
                service.retros.complete(ref, user_id, titles)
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
