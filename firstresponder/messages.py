"""Everything FirstResponder posts in Slack. Text typed by responders is
escaped, so it can never become an @channel ping or a disguised link."""

from __future__ import annotations

import re
from datetime import datetime, timedelta

SECTION_LIMIT = 3000
_BULLET_MARK = re.compile(r"^\s*(?:[-*•]|\d+[.)])\s+")


def escape(text: str | None) -> str:
    return (text or "").replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def bullets(text: str | None) -> list[str]:
    """One bullet per non-empty line, without any bullet marker the responder typed."""
    out = []
    for line in (text or "").splitlines():
        line = _BULLET_MARK.sub("", line).strip()
        if line:
            out.append(line)
    return out


def clip(text: str, limit: int = SECTION_LIMIT) -> str:
    return text if len(text) <= limit else text[: limit - 1] + "…"


def slack_date(when: datetime) -> str:
    """Slack shows this in each reader's own time zone."""
    fallback = when.strftime("%Y-%m-%d %H:%M %Z").strip()
    return f"<!date^{int(when.timestamp())}^{{date_short_pretty}} at {{time}}|{fallback}>"


def duration(delta: timedelta) -> str:
    minutes = max(0, int(delta.total_seconds() // 60))
    days, rem = divmod(minutes, 24 * 60)
    hours, mins = divmod(rem, 60)
    parts = [f"{days}d"] if days else []
    if hours or days:
        parts.append(f"{hours}h")
    parts.append(f"{mins}m")
    return " ".join(parts)


_SLACK_USER = re.compile(r"^[UW][A-Z0-9]+$")


def mention(user_id: str | None) -> str:
    """A Slack mention for a person; anything else (e.g. "api:siem") is shown as text."""
    if not user_id:
        return "nobody yet"
    return f"<@{user_id}>" if _SLACK_USER.match(user_id) else f"`{escape(user_id)}`"


def _section(text: str) -> dict:
    return {"type": "section", "text": {"type": "mrkdwn", "text": clip(text)}}


def _bullet_section(title: str, text: str | None) -> dict:
    items = bullets(text)
    body = "\n".join(f"• {escape(i)}" for i in items) if items else "_Not given._"
    return _section(f"*{title}*\n{body}")


def _next_update(when: datetime | None) -> dict:
    return _section(f"*Next update:* {slack_date(when) if when else '_Not set._'}")


def _context(text: str) -> dict:
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": text}]}


ACTIONS_BLOCK = "fr_actions"
BTN_UPDATE, BTN_ROLES, BTN_NOTE, BTN_TIMELINE, BTN_RESOLVE = (
    "fr_btn_update", "fr_btn_roles", "fr_btn_note", "fr_btn_timeline", "fr_btn_resolve")


def _button(text: str, action_id: str, value: str, style: str | None = None) -> dict:
    button = {"type": "button", "action_id": action_id, "value": value,
              "text": {"type": "plain_text", "text": text}}
    if style:
        button["style"] = style
    return button


def incident_buttons(incident_id: int) -> dict:
    v = str(incident_id)
    return {"type": "actions", "block_id": ACTIONS_BLOCK, "elements": [
        _button("Post update", BTN_UPDATE, v, "primary"),
        _button("Assign roles", BTN_ROLES, v),
        _button("Add note", BTN_NOTE, v),
        _button("Timeline", BTN_TIMELINE, v),
        _button("Resolve", BTN_RESOLVE, v, "danger"),
    ]}


def kickoff_message(*, incident_id, identifier, name, type_name, severity_name, status_name, lead_id,
                    declared_by, summary, current_status, next_steps, next_update, zoom_url, command,
                    roles=(), resolved_after: str | None = None, details=()) -> tuple[str, list[dict]]:
    """The pinned message at the top of the incident channel. It is edited in
    place after every update and role change, so it always shows the current state."""
    title = f"{identifier}: {name}"
    fields = [
        {"type": "mrkdwn", "text": f"*Type*\n{escape(type_name)}"},
        {"type": "mrkdwn", "text": f"*Severity*\n{escape(severity_name)}"},
        {"type": "mrkdwn", "text": f"*Status*\n{escape(status_name)}"},
        {"type": "mrkdwn", "text": f"*Incident Lead*\n{mention(lead_id)}"},
    ]
    fields += [{"type": "mrkdwn", "text": f"*{escape(role_name)}*\n{mention(user)}"} for role_name, user in roles]
    blocks = [
        {"type": "header", "text": {"type": "plain_text", "text": clip(title, 150)}},
        {"type": "section", "fields": fields[:10]},
        _section(f"*Summary*\n{escape(summary) or '_Not given._'}"),
        _bullet_section("Current status", current_status),
        _bullet_section("Next steps", next_steps),
    ]
    if details:
        # names come from config; values are already escaped/formatted by fields.display
        blocks.append(_section("*Details*\n" + "\n".join(f"• *{escape(n)}:* {v}" for n, v in details)))
    if resolved_after is None:
        blocks.append(_next_update(next_update))
    if zoom_url:
        blocks.append(_section(f"*Bridge:* <{zoom_url}|Join the Zoom bridge>"))
    if resolved_after is None:
        blocks.append(incident_buttons(incident_id))
        blocks.append(_context(f"Declared by {mention(declared_by)}. Commands: `{command} help`"))
    else:
        blocks.append(_context(f":white_check_mark: Resolved after {resolved_after}. Declared by {mention(declared_by)}."))
    return title, blocks


def roles_message(identifier: str, changes: list[str], actor: str) -> str:
    return "\n".join([f"Roles for {identifier} changed by {mention(actor)}:"] + [f"• {c}" for c in changes])


def update_message(*, identifier, number, actor, changes, status_name, severity_name, current_status,
                   next_steps, next_update) -> tuple[str, list[dict]]:
    title = f"{identifier} update #{number}"
    lines = [f"*Update #{number}* from {mention(actor)}", f"*Status:* {escape(status_name)}  ·  *Severity:* {escape(severity_name)}"]
    lines += [f"_{escape(c)}_" for c in changes]
    return title, [
        _section("\n".join(lines)),
        _bullet_section("Current status", current_status),
        _bullet_section("Next steps", next_steps),
        _next_update(next_update),
    ]


def resolve_message(*, identifier, actor, took: timedelta, resolution: str) -> tuple[str, list[dict]]:
    title = f"{identifier} is resolved"
    return title, [
        _section(f":white_check_mark: *{identifier} resolved* by {mention(actor)} after {duration(took)}."),
        _section(f"*Resolution*\n{escape(resolution) or '_Not given._'}"),
    ]


def lead_message(identifier: str, lead_id: str, actor: str) -> str:
    if lead_id == actor:
        return f"{mention(lead_id)} is now the incident lead for {identifier}."
    return f"{mention(lead_id)} is now the incident lead for {identifier} (set by {mention(actor)})."


def reminder_text(identifier: str, lead_id: str | None, command: str) -> str:
    return f":alarm_clock: {mention(lead_id)} the next update for {identifier} is due. Post it with `{command} update`."


def announce_text(identifier: str, type_name: str, severity_name: str, lead_id: str | None) -> str:
    # Deliberately no incident name or summary: this goes to a wider channel.
    return (f":rotating_light: {identifier} declared ({escape(severity_name)}, {escape(type_name)}). "
            f"The incident channel is private; ask {mention(lead_id)} if you need to join.")


def announce_resolved_text(identifier: str, took: timedelta) -> str:
    return f":white_check_mark: {identifier} resolved after {duration(took)}."


def timeline_text(identifier: str, events) -> str:
    if not events:
        return f"No timeline entries for {identifier} yet."
    shown = events[-50:]
    lines = [f"*Timeline for {identifier}*" + (f" (last {len(shown)} of {len(events)})" if len(events) > len(shown) else "")]
    for e in shown:
        who = f" {mention(e.actor)}" if e.actor else ""
        lines.append(f"• {slack_date(e.at)}{who}: {escape(e.text)}")
    return "\n".join(lines)


def setup_notes(identifier: str, notes: list[str]) -> str:
    return "\n".join([f"Setup notes for {identifier}:"] + [f"• {n}" for n in notes])


def help_text(command: str) -> str:
    return "\n".join([
        "*FirstResponder*",
        f"`{command}` or `{command} <type>`: declare an incident (e.g. `{command} security`)",
        "In an incident channel:",
        f"`{command} update`: post a status update and set the next update time",
        f"`{command} lead [@person]`: take or hand over the incident lead",
        f"`{command} roles`: assign incident roles",
        f"`{command} note <text>`: add a note to the timeline",
        f"`{command} timeline`: show the timeline (only you see it)",
        f"`{command} resolve`: resolve the incident",
        f"`{command} run [workflow]`: list or run the manual workflows",
        "The pinned message in each incident channel has buttons for the same actions.",
    ])
