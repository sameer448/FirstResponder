"""Runbooks: checklists for a kind of incident, defined in firstresponder.yaml.

Attaching a runbook to an incident turns its steps into tasks (remembering the
runbook and section), so steps are assigned, ticked off, reminded and measured
exactly like any other task. A runbook is attached

- automatically, when it has auto_attach and an incident matches its `when`
  (on declare, and when the severity changes),
- by hand, with `/ir runbook <id>`, from the web UI, or through the API,
- by a workflow step: `action: incident.attach_runbook`.

Each runbook is attached at most once per incident.
"""

from __future__ import annotations

import logging
from datetime import timedelta, timezone

from . import events, messages
from .config import RunbookDef
from .service import IncidentError, task_dict

log = logging.getLogger(__name__)


class RunbookFlow:
    def __init__(self, service):
        self.service = service

    @property
    def config(self):
        return self.service.config

    @property
    def repo(self):
        return self.service.repo

    # ---- reading --------------------------------------------------------------------------

    def available(self, inc) -> list[RunbookDef]:
        """Runbooks that fit this incident and are not attached yet."""
        attached = set(self.repo.runbooks_attached(inc.id))
        return [r for r in self.config.runbooks if r.applies(inc) and r.id not in attached]

    def progress(self, incident_id: int) -> list[dict]:
        """Attached runbooks with their steps grouped by section, in the order they were attached."""
        tasks = [t for t in self.repo.tasks(incident_id) if t.runbook]
        out = []
        for rb_id in self.repo.runbooks_attached(incident_id):
            steps = [t for t in tasks if t.runbook == rb_id]
            rb = self.config.runbook(rb_id)
            sections: list[tuple[str | None, list]] = []
            for t in steps:
                if not sections or sections[-1][0] != t.section:
                    sections.append((t.section, []))
                sections[-1][1].append(t)
            done = sum(1 for t in steps if t.is_done)
            out.append({"id": rb_id, "title": rb.title if rb else rb_id, "url": rb.url if rb else None,
                        "defined": rb is not None, "sections": sections, "done": done, "total": len(steps),
                        "percent": round(100 * done / len(steps)) if steps else 0})
        return out

    # ---- attaching ------------------------------------------------------------------------

    def _assignee(self, inc, step, roles: dict, notes: list[str]) -> str | None:
        if step.assignee == "lead":
            if not inc.lead_id:
                notes.append(f"No lead yet for: {step.title}")
            return inc.lead_id
        if step.assignee and step.assignee.startswith("role:"):
            slug = step.assignee[5:]
            who = roles.get(slug)
            if not who:
                name = next((r.name for r in self.config.roles if r.slug == slug), slug)
                notes.append(f"Nobody holds the {name} role yet for: {step.title}")
            return who
        return None

    def attach(self, incident_id: int, runbook_id: str, actor: str) -> list:
        svc = self.service
        rb = self.config.runbook(runbook_id)
        if rb is None:
            known = ", ".join(r.id for r in self.config.runbooks) or "none are defined"
            raise IncidentError(f"There is no runbook {runbook_id!r} ({known}).")
        inc = svc.repo.get(incident_id)
        if inc is None:
            raise IncidentError("That incident no longer exists.")
        if rb.id in self.repo.runbooks_attached(inc.id):
            raise IncidentError(f"{rb.title} is already attached to {svc.identifier(inc)}.")
        now = svc.clock()
        roles = self.repo.roles(inc.id)
        notes: list[str] = []
        rows = []
        for step in rb.steps:
            due = (now + timedelta(minutes=step.due_in_minutes)).astimezone(timezone.utc) \
                if step.due_in_minutes else None
            rows.append({"incident_id": inc.id, "title": step.title, "assignee": self._assignee(inc, step, roles, notes),
                         "due_at": due, "created_by": actor, "created_at": now, "runbook": rb.id,
                         "section": step.section})
        tasks = self.repo.add_tasks(rows)
        self.repo.add_event(inc.id, "runbook", actor, f"Runbook attached: {rb.title} ({len(tasks)} steps)", now)
        if inc.channel_id:
            assignees = sorted({t.assignee for t in tasks if t.assignee})
            if assignees and inc.is_open:
                for problem in svc._add_members(inc.channel_id, assignees):
                    svc._post(inc.channel_id, f":warning: {problem}")
            text, blocks = messages.runbook_message(svc.identifier(inc), inc.id, rb, tasks, actor, notes)
            svc._post(inc.channel_id, text, blocks)
            if rb.url:
                try:
                    svc.slack.bookmarks_add(channel_id=inc.channel_id, title=f"Runbook: {rb.title}"[:80],
                                            type="link", link=rb.url)
                except Exception as exc:
                    log.info("%s: could not bookmark runbook %s: %s", svc.identifier(inc), rb.id, exc)
        svc._refresh_kickoff(inc)
        svc._publish(events.RUNBOOK_ATTACHED, inc, actor, {"runbook": rb.id, "title": rb.title,
                                                   "tasks": [task_dict(t) for t in tasks]})
        return tasks

    def auto_attach(self, inc, actor: str) -> list[str]:
        """Attach every auto_attach runbook that now fits the incident. Never raises."""
        attached = []
        for rb in self.config.runbooks:
            if not rb.auto_attach or not rb.applies(inc):
                continue
            try:
                if rb.id not in self.repo.runbooks_attached(inc.id):
                    self.attach(inc.id, rb.id, actor)
                    attached.append(rb.id)
            except Exception:
                log.exception("%s: could not attach runbook %s", self.service.identifier(inc), rb.id)
        return attached

    # ---- Slack ----------------------------------------------------------------------------

    def menu_text(self, inc) -> str:
        cmd = self.config.slash_command
        lines = []
        for p in self.progress(inc.id):
            lines.append(f":clipboard: *{messages.escape(p['title'])}*: {p['done']} of {p['total']} steps done")
        available = self.available(inc)
        if available:
            lines.append("Runbooks you can attach:" if lines else "No runbook is attached yet. You can attach:")
            lines += [f"• `{cmd} runbook {r.id}`: {messages.escape(r.title)} ({len(r.steps)} steps)" for r in available]
        if not lines:
            return "No runbooks fit this incident. Define them under `runbooks:` in firstresponder.yaml."
        lines.append("Tick steps off with the *Tasks* button.")
        return "\n".join(lines)

