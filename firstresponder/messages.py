"""Everything FirstResponder posts in Slack. Text typed by responders is
escaped, so it can never become an @channel ping or a disguised link.

Layout conventions: one header per message, a context line under it for
the at-a-glance facts (severity, status, type), dividers between the
"what is going on" and "what you can do" parts, and buttons last."""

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


def slack_date(when: datetime, fmt: str = "{date_short_pretty} at {time}") -> str:
    """Slack shows this in each reader's own time zone."""
    fallback = when.strftime("%Y-%m-%d %H:%M %Z").strip()
    return f"<!date^{int(when.timestamp())}^{fmt}|{fallback}>"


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
        return "_unassigned_"
    return f"<@{user_id}>" if _SLACK_USER.match(user_id) else f"`{escape(user_id)}`"


# ---- block helpers ------------------------------------------------------------------

def _section(text: str) -> dict:
    return {"type": "section", "text": {"type": "mrkdwn", "text": clip(text)}}


def _header(text: str) -> dict:
    return {"type": "header", "text": {"type": "plain_text", "text": clip(text, 150), "emoji": True}}


def _divider() -> dict:
    return {"type": "divider"}


def _context(*texts: str) -> dict:
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": clip(t)} for t in texts if t][:10]}


def _fields(pairs) -> list[dict]:
    """Two-column label/value grid; Slack allows 10 fields per section."""
    items = [{"type": "mrkdwn", "text": clip(f"*{label}*\n{value}", 2000)} for label, value in pairs]
    return [{"type": "section", "fields": items[i:i + 10]} for i in range(0, len(items), 10)]


def _bullet_list(text: str | None, empty: str = "_Nothing yet._") -> str:
    items = bullets(text)
    return "\n".join(f"• {escape(i)}" for i in items) if items else empty


def _titled(icon: str, title: str, body: str) -> dict:
    return _section(f"{icon} *{title}*\n{body}")


# ---- buttons --------------------------------------------------------------------------

ACTIONS_BLOCK = "fr_actions"
BTN_UPDATE, BTN_ROLES, BTN_NOTE, BTN_TIMELINE, BTN_RESOLVE = (
    "fr_btn_update", "fr_btn_roles", "fr_btn_note", "fr_btn_timeline", "fr_btn_resolve")
BTN_TASKS = "fr_btn_tasks"
BTN_MORE = "fr_btn_more"     # overflow menu; each option's value is "<kind>:<incident id>"
BTN_LINK = "fr_btn_link"     # link buttons (Zoom, web UI); Slack still sends a click event


def _button(text: str, action_id: str, value: str, style: str | None = None, url: str | None = None) -> dict:
    button = {"type": "button", "action_id": action_id, "value": value,
              "text": {"type": "plain_text", "text": text, "emoji": True}}
    if style:
        button["style"] = style
    if url:
        button["url"] = url
    return button


def _overflow(incident_id: int, items: list[tuple[str, str]], links: list[tuple[str, str]]) -> dict:
    options = [{"text": {"type": "plain_text", "text": label, "emoji": True}, "value": f"{kind}:{incident_id}"}
               for label, kind in items]
    options += [{"text": {"type": "plain_text", "text": label, "emoji": True}, "value": f"link:{incident_id}",
                 "url": url} for label, url in links]
    return {"type": "overflow", "action_id": BTN_MORE, "options": options[:5]}


def incident_buttons(incident_id: int, *, zoom_url: str | None = None, web_url: str | None = None,
                     catch_up: bool = False, forms: bool = False) -> dict:
    v = str(incident_id)
    elements = [
        _button(":mega: Post update", BTN_UPDATE, v, "primary"),
        _button(":busts_in_silhouette: Roles", BTN_ROLES, v),
        _button(":ballot_box_with_check: Tasks", BTN_TASKS, v),
        _button(":memo: Note", BTN_NOTE, v),
    ]
    if zoom_url:
        elements.append(_button(":video_camera: Join bridge", BTN_LINK, v, url=zoom_url))
    elements.append(_button(":white_check_mark: Resolve", BTN_RESOLVE, v, "danger"))
    links = [(":globe_with_meridians: Open in web UI", web_url)] if web_url else []
    items = [(":scroll: Timeline", "timeline")] + ([(":clipboard: Forms", "forms")] if forms else []) \
        + ([(":sparkles: Catch me up", "catchup")] if catch_up else [])
    elements.append(_overflow(incident_id, items, links))
    return {"type": "actions", "block_id": ACTIONS_BLOCK, "elements": elements}


# ---- the pinned incident card ------------------------------------------------------------

def kickoff_message(*, incident_id, identifier, name, type_name, severity_name, status_name, lead_id,
                    declared_by, summary, current_status, next_steps, next_update, zoom_url, command,
                    roles=(), resolved_after: str | None = None, details=(), severity_emoji: str = ":red_circle:",
                    status_emoji: str = ":mag:", created_at: datetime | None = None, tasks: tuple[int, int] = (0, 0),
                    update_count: int = 0, web_url: str | None = None,
                    private: bool = False, catch_up: bool = False, forms: bool = False,
                    drill: bool = False) -> tuple[str, list[dict]]:
    """The pinned message at the top of the incident channel. It is edited in
    place after every update, role change and task change, so it always shows
    the current state."""
    resolved = resolved_after is not None
    title = f"{identifier}: {escape(name)}"  # also the notification text, which Slack parses
    icon = ":white_check_mark:" if resolved else severity_emoji
    declared = (f"Declared {slack_date(created_at)} by {mention(declared_by)}" if created_at
                else f"Declared by {mention(declared_by)}")
    blocks = [
        _header(f"{icon} {'PRACTICE · ' if drill else ''}{identifier}: {name}"),  # plain_text: never parsed
        _context(f"{severity_emoji} *{escape(severity_name)}*", f"{status_emoji} *{escape(status_name)}*",
                 f":label: {escape(type_name)}", ":lock: *Private*" if private else "", declared),
    ]
    if drill:
        blocks.append(_section(":test_tube: *This is a practice incident (drill).* Nothing here is real: paging, "
                               "tickets and other outside calls are skipped, nobody else was invited or told, "
                               "and it is left out of the metrics. Try every button."))
    if resolved:
        blocks.append(_section(f":checkered_flag: *Resolved* after {resolved_after}."))
    people = [("Incident Lead", mention(lead_id))] + [(escape(n), mention(u)) for n, u in roles]
    if not resolved:
        people.append(("Next update", slack_date(next_update) if next_update else "_Not set_"))
    blocks += _fields(people)
    blocks += [
        _divider(),
        _titled(":memo:", "Summary", escape(summary) or "_No summary yet._"),
        _titled(":round_pushpin:", "Current status", _bullet_list(current_status)),
        _titled(":arrow_forward:", "Next steps", _bullet_list(next_steps)),
    ]
    if details:
        # names come from config; values are already escaped/formatted by fields.display
        blocks += [_divider()] + _fields([(escape(n), v) for n, v in details])
    done, total = tasks
    stats = [f":ballot_box_with_check: Tasks {done}/{total} done" if total else ":ballot_box_with_check: No tasks yet",
             f":mega: {update_count} update{'' if update_count == 1 else 's'}"]
    if zoom_url and resolved:
        stats.append(f":video_camera: <{zoom_url}|Bridge>")
    blocks += [_context(*stats), _divider()]
    if not resolved:
        blocks.append(incident_buttons(incident_id, zoom_url=zoom_url, web_url=web_url, catch_up=catch_up,
                                       forms=forms))
        blocks.append(_context(f":bulb: Every button also works as a command: `{command} help`"))
    elif web_url:
        blocks.append(_context(f":globe_with_meridians: <{web_url}|Timeline, tasks and retrospective>"))
    return title, blocks


def channel_topic(*, identifier: str, severity_name: str, status_name: str, severity_emoji: str,
                  status_emoji: str) -> str:
    """Slack renders emoji codes in topics. Topics are capped at 250 characters."""
    return clip(f"{severity_emoji} {severity_name} · {status_emoji} {status_name} · {identifier}", 250)


# ---- updates -------------------------------------------------------------------------------

def update_message(*, identifier, number, actor, changes, status_name, severity_name, current_status,
                   next_steps, next_update, severity_emoji: str = ":red_circle:",
                   status_emoji: str = ":mag:") -> tuple[str, list[dict]]:
    """changes: [(label, before, after), ...] already formatted for Slack."""
    title = f"{identifier} update #{number}"
    blocks = [
        _section(f":mega: *Update #{number}* on {identifier} from {mention(actor)}"),
        _context(f"{severity_emoji} *{escape(severity_name)}*", f"{status_emoji} *{escape(status_name)}*"),
    ]
    if changes:
        lines = [f"• *{escape(label)}:* ~{before}~ → *{after}*" for label, before, after in changes]
        blocks.append(_titled(":arrows_counterclockwise:", "What changed", "\n".join(lines)))
    blocks += [
        _titled(":round_pushpin:", "Current status", _bullet_list(current_status)),
        _titled(":arrow_forward:", "Next steps", _bullet_list(next_steps)),
        _context(f":alarm_clock: Next update {slack_date(next_update) if next_update else '_not set_'}"),
    ]
    return title, blocks


def resolve_message(*, identifier, name="", actor, took: timedelta, resolution: str, update_count: int = 0,
                    tasks: tuple[int, int] = (0, 0), severity_name: str = "", details=(),
                    web_url: str | None = None) -> tuple[str, list[dict]]:
    title = f"{identifier} is resolved"
    done, total = tasks
    who = f"*{escape(name)}* was resolved" if name else "Resolved"
    blocks = [
        _header(f":white_check_mark: {identifier} resolved"),
        _section(f"{who} by {mention(actor)} after *{duration(took)}*."),
    ]
    blocks += _fields([
        ("Time to resolve", duration(took)),
        ("Severity", escape(severity_name) or "–"),
        ("Updates posted", str(update_count)),
        ("Tasks", f"{done}/{total} done" if total else "None"),
    ])
    blocks.append(_titled(":checkered_flag:", "Resolution", escape(resolution) or "_Not given._"))
    if details:
        blocks += _fields([(escape(n), v) for n, v in details])
    left = total - done
    if left:
        blocks.append(_context(f":warning: {left} task{'s are' if left != 1 else ' is'} still open. "
                               "Follow-ups stay tracked after the incident is resolved."))
    if web_url:
        blocks.append(_context(f":globe_with_meridians: <{web_url}|Open the retrospective>"))
    return title, blocks


def roles_message(identifier: str, changes: list[str], actor: str) -> str:
    return "\n".join([f":busts_in_silhouette: Roles for {identifier} changed by {mention(actor)}:"]
                     + [f"• {c}" for c in changes])


def lead_message(identifier: str, lead_id: str, actor: str) -> str:
    if lead_id == actor:
        return f":crown: {mention(lead_id)} is now the incident lead for {identifier}."
    return f":crown: {mention(lead_id)} is now the incident lead for {identifier} (set by {mention(actor)})."


def reminder_message(identifier: str, lead_id: str | None, command: str, incident_id: int,
                     minutes_before: int) -> tuple[str, list[dict]]:
    when = f"in {minutes_before} minutes" if minutes_before else "now"
    text = f"{mention(lead_id)} the next update for {identifier} is due {when}."
    return text, [
        _section(f":alarm_clock: {text}"),
        {"type": "actions", "elements": [_button(":mega: Post update", BTN_UPDATE, str(incident_id), "primary")]},
        _context(f"Or run `{command} update`."),
    ]


def announce_message(identifier: str, type_name: str, severity_name: str, severity_emoji: str,
                     lead_id: str | None) -> tuple[str, list[dict]]:
    # Deliberately no incident name or summary: this goes to a wider channel.
    text = f":rotating_light: {identifier} declared ({severity_name}, {type_name})"
    return text, [
        _section(f":rotating_light: *{identifier} declared*"),
        _context(f"{severity_emoji} *{escape(severity_name)}*", f":label: {escape(type_name)}",
                 f":crown: {mention(lead_id)}"),
        _context("The incident channel is private; ask the lead if you need to join."),
    ]


def overdue_text(identifier: str, lead_id: str | None, due: datetime, command: str) -> str:
    return (f":warning: The update for {identifier} was due {slack_date(due, '{time}')} and is overdue. "
            f"{mention(lead_id)}, post one with `{command} update` or the *Post update* button.")


def announce_resolved_text(identifier: str, took: timedelta) -> str:
    return f":white_check_mark: {identifier} resolved after {duration(took)}."


# ---- timeline ---------------------------------------------------------------------------------

TIMELINE_ICONS = {
    "declared": ":rotating_light:", "update": ":mega:", "lead": ":crown:", "roles": ":busts_in_silhouette:",
    "note": ":memo:", "field": ":pencil2:", "task": ":ballot_box_with_check:", "task_done": ":white_check_mark:",
    "resolved": ":checkered_flag:", "error": ":warning:", "overdue": ":hourglass:", "alert": ":bell:", "retro": ":mag:", "form": ":clipboard:", "runbook": ":clipboard:",
}


def timeline_text(identifier: str, events) -> str:
    if not events:
        return f"No timeline entries for {identifier} yet."
    shown = events[-50:]
    lines = [f":scroll: *Timeline for {identifier}*"
             + (f" (last {len(shown)} of {len(events)})" if len(events) > len(shown) else "")]
    for e in shown:
        icon = TIMELINE_ICONS.get(e.kind, ":small_blue_diamond:")
        who = f" {mention(e.actor)}" if e.actor else ""
        lines.append(f"{icon} {slack_date(e.at, '{date_short} {time}')}{who}: {escape(e.text)}")
    return clip("\n".join(lines), 39000)


# ---- tasks ----------------------------------------------------------------------------------------

def task_line(task) -> str:
    bits = []
    if task.assignee:
        bits.append(mention(task.assignee))
    if task.due_at and not task.is_done:
        bits.append(f"due {slack_date(task.due_at, '{date_short_pretty}')}")
    meta = f"  ·  {'  ·  '.join(bits)}" if bits else ""
    if task.is_done:
        return f":white_check_mark: ~{escape(task.title)}~{meta}"
    return f":white_square: {escape(task.title)}{meta}"


def task_created_message(identifier: str, task, actor: str) -> tuple[str, list[dict]]:
    text = f"New task on {identifier}: {escape(task.title)}"
    return text, [_section(f":ballot_box_with_check: *New task* from {mention(actor)}\n{task_line(task)}")]


def runbook_message(identifier: str, incident_id: int, runbook, tasks, actor: str,
                    notes: list[str] | None = None) -> tuple[str, list[dict]]:
    """The checklist posted when a runbook is attached."""
    text = f"Runbook attached to {identifier}: {runbook.title}"
    blocks = [_section(f":clipboard: *Runbook: {escape(runbook.title)}*  ·  {len(tasks)} steps, attached by "
                       f"{mention(actor)}" + (f"\n{escape(runbook.description)}" if runbook.description else ""))]
    section, lines = None, []

    def flush():
        if lines:
            title = f"*{escape(section)}*\n" if section else ""
            blocks.append(_section(title + "\n".join(lines)))

    for t in tasks:
        if t.section != section:
            flush()
            section, lines = t.section, []
        lines.append(task_line(t))
    flush()
    if notes:
        blocks.append(_context(*[f":warning: {escape(n)}" for n in notes[:5]]))
    elements = [_button(":ballot_box_with_check: Tick off steps", BTN_TASKS, str(incident_id), "primary")]
    if runbook.url:
        elements.append(_button(":book: Full runbook", BTN_LINK, str(incident_id), url=runbook.url))
    blocks.append({"type": "actions", "elements": elements})
    return text, blocks[:50]


def task_done_message(task, actor: str) -> str:
    return f":white_check_mark: {mention(actor)} completed *{escape(task.title)}*"


def tasks_text(identifier: str, tasks) -> str:
    if not tasks:
        return f"No tasks on {identifier} yet. Add one with the *Tasks* button or `task <text>`."
    open_ = [t for t in tasks if not t.is_done]
    done = [t for t in tasks if t.is_done]
    lines = [f":ballot_box_with_check: *Tasks for {identifier}* ({len(done)}/{len(tasks)} done)"]
    lines += [task_line(t) for t in open_ + done]
    return clip("\n".join(lines), 39000)


# ---- misc ---------------------------------------------------------------------------------------

def setup_notes(identifier: str, notes: list[str]) -> str:
    return "\n".join([f":warning: *Setup notes for {identifier}*"] + [f"• {n}" for n in notes])


def declared_dm(identifier: str, channel: str) -> str:
    return f":rotating_light: {identifier} is declared. Your incident channel is <#{channel}>."


def help_text(command: str) -> str:
    return "\n".join([
        ":rotating_light: *FirstResponder*",
        f"`{command}` or `{command} <type>`: declare an incident (e.g. `{command} security`)",
        f":test_tube: `{command} drill`: start a practice incident (no paging, not in the metrics)",
        "",
        "*In an incident channel*",
        f":mega: `{command} update`: post a status update and set the next update time",
        f":crown: `{command} lead [@person]`: take or hand over the incident lead",
        f":busts_in_silhouette: `{command} roles`: assign incident roles",
        f":ballot_box_with_check: `{command} task <text> [@person]`: add a follow-up task",
        f":ballot_box_with_check: `{command} tasks`: see and tick off tasks",
        f":memo: `{command} note <text>`: add a note to the timeline",
        f":mag: `{command} retro`: start the retrospective, or add your answers to it",
        f":clipboard: `{command} form [name]`: list the forms for this incident, or open one",
        f":books: `{command} runbook [name]`: see runbook progress and the ones you can attach, or attach one",
        f":sparkles: `{command} summary`: catch up on the incident (when AI assistance is on; only you see it)",
        f":scroll: `{command} timeline`: show the timeline (only you see it)",
        f":white_check_mark: `{command} resolve`: resolve the incident",
        f":gear: `{command} run [workflow]`: list or run the manual workflows",
        "",
        "The pinned message in each incident channel has buttons for the same actions.",
    ])
