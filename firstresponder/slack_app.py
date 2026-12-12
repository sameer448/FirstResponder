"""Wire FirstResponder into a Slack Bolt app."""

from __future__ import annotations

import logging
import re
from datetime import datetime, timezone

from slack_bolt import App

from . import forms
from . import retros
from .commands import (FORM_VIEW, handle_button, handle_command, handle_form_action, handle_form_change,
                       handle_retro_action, handle_submission)
from .config import Config
from .service import IncidentService

log = logging.getLogger(__name__)


def _now() -> datetime:
    return datetime.now(timezone.utc)


def build_app(*, bolt: App, config: Config, service: IncidentService, engine=None) -> App:
    """Handlers read service.config on every call, so settings saved in the
    web UI apply at once. Only the slash command name needs a restart."""

    @bolt.command(config.slash_command)
    def on_command(ack, command, client, respond):
        ack()
        try:
            handle_command(command, client=client, respond=respond, service=service, config=service.config,
                           now=_now(), engine=engine)
        except Exception:
            log.exception("%s failed", config.slash_command)
            respond("Something went wrong. The details are in the FirstResponder log.")

    @bolt.action(re.compile(r"^fr_btn_"))
    def on_button(ack, body, action, client):
        ack()
        value = action.get("value") or (action.get("selected_option") or {}).get("value", "")
        try:
            handle_button(action["action_id"], value, user_id=body["user"]["id"],
                          channel_id=body["channel"]["id"], trigger_id=body["trigger_id"], client=client,
                          service=service, config=service.config, now=_now())
        except Exception:
            log.exception("Button %s failed", action.get("action_id"))

    # Type, severity or a controlling custom field changed inside an open form
    # (only those inputs dispatch, and only when some field depends on them):
    # re-render the form so dependent fields appear or disappear.
    for block_id in (forms.B_TYPE, forms.B_SEVERITY, re.compile(r"^cf_")):
        @bolt.action({"block_id": block_id, "action_id": forms.ACTION})
        def on_form_change(ack, body, client):
            ack()
            try:
                handle_form_change(body["view"], client=client, service=service, config=service.config,
                                   now=_now())
            except Exception:
                log.exception("Could not re-render the form")

    @bolt.action(re.compile(r"^fr_retro_"))
    def on_retro_button(ack, body, action, client):
        ack()
        try:
            handle_retro_action(action["action_id"], action.get("value", ""), user_id=body["user"]["id"],
                                channel_id=body["channel"]["id"], trigger_id=body["trigger_id"], client=client,
                                service=service)
        except Exception:
            log.exception("Retrospective button %s failed", action.get("action_id"))

    @bolt.action("fr_form_open")
    def on_form_open(ack, body, action, client):
        ack()
        try:
            handle_form_action(action.get("value", ""), user_id=body["user"]["id"],
                               channel_id=(body.get("channel") or {}).get("id", ""), trigger_id=body["trigger_id"],
                               client=client, service=service)
        except Exception:
            log.exception("Opening a form failed")

    for callback_id in (forms.DECLARE, forms.UPDATE, forms.RESOLVE, forms.ROLES, forms.NOTE, forms.TASKS,
                        retros.SKIP_VIEW, retros.ANSWER_VIEW, retros.FOLLOW_UPS_VIEW, FORM_VIEW):
        @bolt.view(callback_id)
        def on_submit(ack, body, view, client):
            user_id = body["user"]["id"]
            handle_submission(view["callback_id"], view, user_id, service=service, config=service.config,
                              now=_now(),
                              ack=ack, notify=lambda text: client.chat_postMessage(channel=user_id, text=text))

    return bolt
