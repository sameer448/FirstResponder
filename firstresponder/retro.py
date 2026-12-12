"""A retrospective draft in Markdown, built from what FirstResponder recorded:
facts, people, custom fields, the timeline and the follow-up tasks. The
prompts at the end are for the team to fill in."""

from __future__ import annotations

import re
from datetime import datetime
from typing import Callable

from . import fields
from .messages import duration


_MENTION = re.compile(r"<@([UW][A-Z0-9]+)(?:\|[^>]*)?>")
_CHANNEL = re.compile(r"<#([CG][A-Z0-9]+)(?:\|([^>]*))?>")


def readable(text: str, person: Callable[[str | None], str]) -> str:
    """Timeline text is stored with Slack markup; show people's names instead."""
    text = _MENTION.sub(lambda m: "@" + (person(m.group(1)) or m.group(1)), str(text or ""))
    text = _CHANNEL.sub(lambda m: "#" + (m.group(2) or m.group(1)), text)
    return text.replace("_unassigned_", "unassigned")


def _md(text) -> str:
    """Neutralise Markdown/HTML in recorded text so it cannot restyle the document."""
    out = str(text or "").replace("\\", "\\\\")
    for ch in "`*_[]<>|#":
        out = out.replace(ch, "\\" + ch)
    return out


def build(inc, *, config, roles: dict, events, tasks, person: Callable[[str | None], str],
          now: datetime, retro=None, responses=()) -> str:
    ident = f"{config.identifier_prefix}-{inc.id}"
    tz = config.tz

    def when(dt: datetime | None) -> str:
        return dt.astimezone(tz).strftime("%Y-%m-%d %H:%M %Z") if dt else "–"

    sev = config.severity(inc.severity_slug)
    itype = config.incident_type(inc.type_slug)
    status = config.status(inc.status_slug)
    end = inc.resolved_at or now
    lines = [
        f"# {ident}: {_md(inc.name)}",
        "",
        f"- **Severity:** {_md(sev.name if sev else inc.severity_slug)}",
        f"- **Type:** {_md(itype.name if itype else inc.type_slug)}",
        f"- **Status:** {_md(status.name if status else inc.status_slug)}",
        f"- **Declared:** {when(inc.created_at)} by {_md(person(inc.declared_by))}",
        f"- **Resolved:** {when(inc.resolved_at)}" if inc.resolved_at else "- **Resolved:** not yet",
        f"- **Duration:** {duration(end - inc.created_at)}{'' if inc.resolved_at else ' (still open)'}",
        f"- **Updates posted:** {inc.update_count or 0}",
        "",
        "## People",
        "",
        f"- **Incident Lead:** {_md(person(inc.lead_id))}",
    ]
    lines += [f"- **{_md(r.name)}:** {_md(person(roles.get(r.slug)))}" for r in config.roles if roles.get(r.slug)]
    lines += ["", "## Summary", "", _md(inc.summary) or "_No summary._", ""]
    if inc.resolution:
        lines += ["## Resolution", "", _md(inc.resolution), ""]

    values = inc.custom_fields or {}
    shown = [f for f in fields.active_fields(config.custom_fields, inc.type_slug, inc.severity_slug, values)
             if values.get(f.slug) not in (None, "", [])]
    if shown:
        lines += ["## Details", ""]
        for f in shown:
            value = values[f.slug]
            if f.type == "user":
                value = person(value)
            elif f.type == "multi_user":
                value = ", ".join(person(u) for u in value)
            else:
                value = fields.plain(value)
            lines.append(f"- **{_md(f.name)}:** {_md(value)}")
        lines.append("")

    lines += ["## Timeline", "", "| Time | Who | What |", "| --- | --- | --- |"]
    for e in events:
        what = _md(readable(e.text, person)).replace("\n", " ")
        lines.append(f"| {when(e.at)} | {_md(person(e.actor)) if e.actor else ''} | {what} |")
    lines.append("")

    lines += ["## Follow-up tasks", ""]
    if tasks:
        for t in tasks:
            meta = []
            if t.assignee:
                meta.append(f"owner {person(t.assignee)}")
            if t.due_at:
                meta.append(f"due {t.due_at.astimezone(tz):%Y-%m-%d}")
            if t.is_done:
                meta.append(f"done {t.done_at.astimezone(tz):%Y-%m-%d}")
            lines.append(f"- [{'x' if t.is_done else ' '}] {_md(t.title)}" + (f" ({_md(', '.join(meta))})" if meta else ""))
    else:
        lines.append("_No tasks were recorded._")
    summary = (retro.summary or {}) if retro is not None else {}
    if retro is not None and retro.status == "skipped":
        lines += ["", "## Retrospective", "", f"Not held: {_md(retro.skipped_reason)}", ""]
        return "\n".join(lines)
    if summary.get("summary"):
        lines += ["", "## Summary" + (" (drafted by AI, reviewed by the team)" if summary.get("ai") else ""), "",
                  _md(summary["summary"]), ""]
        for title, key in (("Went well", "went_well"), ("To improve", "to_improve")):
            if summary.get(key):
                lines += [f"### {title}", ""] + [f"- {_md(i)}" for i in summary[key]] + [""]
    if responses:
        lines += ["", "## What people said", ""]
        for q in config.retrospectives.questions:
            said = [(r.user_id, (r.answers or {}).get(q.slug)) for r in responses if (r.answers or {}).get(q.slug)]
            if said:
                lines += [f"### {_md(q.prompt)}", ""]
                lines += [f"- **{_md(person(u))}:** {_md(a).replace(chr(10), ' ')}" for u, a in said] + [""]
        return "\n".join(lines)
    lines += ["", "## Discussion", ""]
    for q in config.retrospectives.questions:
        lines += [f"### {_md(q.prompt)}", ""]
    return "\n".join(lines)
