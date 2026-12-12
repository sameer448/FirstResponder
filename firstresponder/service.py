"""The incident lifecycle: declare, update, hand over the lead, note, resolve.

On declare, FirstResponder's own bot creates the private channel, so the
channel is private by construction and the bot can always manage it. Setup
steps after channel creation fail independently: a failed invite, bookmark
or Zoom call is posted as a setup note and the rest still happens."""

from __future__ import annotations

import logging
import re
from collections import defaultdict
from datetime import datetime, timedelta, timezone
from typing import Callable

from . import events, fields, messages
from .config import RESOLVED, Config, IncidentType, Link
from .db import Incident, Repository, Task
from .forms import Declaration, Update
from .naming import channel_name, numbered

log = logging.getLogger(__name__)

SCHEDULE_LIMIT = timedelta(days=120)  # chat.scheduleMessage refuses anything later
INVITE_BATCH = 1000
_USER_GROUP_ID = re.compile(r"^S[A-Z0-9]{6,}$")


def _iso(value: datetime | None) -> str | None:
    return value.astimezone(timezone.utc).isoformat().replace("+00:00", "Z") if value else None


def task_dict(task: Task) -> dict:
    return {"id": task.id, "incident_id": task.incident_id, "title": task.title, "assignee": task.assignee,
            "due_at": _iso(task.due_at), "done": task.is_done, "done_by": task.done_by,
            "done_at": _iso(task.done_at), "created_by": task.created_by, "created_at": _iso(task.created_at),
            "runbook": task.runbook, "section": task.section}


class IncidentError(Exception):
    """Something the person who ran the command should be told."""


def slack_error(exc: Exception) -> str:
    resp = getattr(exc, "response", None)
    try:
        code = resp.get("error") if resp is not None else None
    except Exception:
        code = None
    return str(code or exc or type(exc).__name__)


class IncidentService:
    def __init__(self, *, config: Config, repo: Repository, slack, bot_user_id: str | None = None,
                 zoom=None, clock: Callable[[], datetime] | None = None, events=None):
        self.config = config
        self.repo = repo
        self.slack = slack
        self.bot_user_id = bot_user_id
        self.zoom = zoom
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.events = events
        self.retros = None      # retros.RetroFlow, set at start-up
        self.assistant = None   # ai.Assistant, set at start-up
        self.forms = None       # customforms.FormsFlow, set at start-up
        self.runbooks = None    # runbooks.RunbookFlow, set at start-up

    def _publish(self, event_type: str, inc: Incident, actor: str | None, data: dict | None = None) -> None:
        if self.events is None:
            return
        try:
            self.events.publish(event_type, inc, actor, data)
        except Exception:  # an event-log problem must never break incident handling
            log.exception("%s: could not record %s", self.identifier(inc), event_type)

    def identifier(self, inc: Incident) -> str:
        return f"{self.config.identifier_prefix}-{inc.id}"

    # ---- declare --------------------------------------------------------------

    def declare(self, decl: Declaration, user_id: str, actor: str | None = None) -> Incident:
        """user_id: the Slack user who declares and leads. actor: who asked, if not
        that person (e.g. "api:siem" for the REST API)."""
        now = self.clock()
        actor = actor or user_id
        itype = self.config.incident_type(decl.type_slug)
        if itype is None:
            raise IncidentError(f"Unknown incident type {decl.type_slug!r}")
        inc = self.repo.create(
            name=decl.name, summary=decl.summary, type_slug=itype.slug, severity_slug=decl.severity_slug,
            status_slug=self.config.statuses[0].slug, declared_by=user_id, lead_id=user_id,
            current_status=decl.current_status, next_steps=decl.next_steps, next_update_at=decl.next_update,
            update_count=0, resolution="", created_at=now, custom_fields=dict(decl.custom_fields),
            is_private=bool(decl.private or itype.private), is_drill=bool(decl.drill),
        )
        ident = self.identifier(inc)
        self.repo.add_event(inc.id, "declared", actor, f"Declared {ident}: {decl.name}", now)
        # incident.declared is published once setup is finished (below), so
        # webhooks and workflows see the incident with its channel, bridge and
        # kickoff message already in place.

        try:
            # A private incident's channel is named by its identifier, not its name.
            label = ident if inc.is_private else decl.name
            channel, name = self._create_channel(itype, f"drill {label}" if inc.is_drill else label, now)
        except Exception as exc:
            reason = slack_error(exc)
            log.error("%s: could not create the channel: %s", ident, reason)
            self.repo.add_event(inc.id, "error", None, f"Could not create the Slack channel: {reason}", now)
            self._dm(user_id, f"{ident} was recorded, but its Slack channel could not be created ({reason}).")
            self._auto_runbooks(inc, actor)
            self._publish(events.DECLARED, inc, actor)
            return inc
        inc = self.repo.update(inc.id, channel_id=channel, channel_name=name)
        self._publish(events.CHANNEL_CREATED, inc, actor, {"channel_id": channel, "channel_name": name})

        notes: list[str] = []
        # A drill invites only the person who started it (they add others), and
        # makes no bridge and no announcement: it disturbs nobody by surprise.
        self._invite(channel, itype, user_id, notes, only_declarer=inc.is_drill)
        zoom_url = None if inc.is_drill else self._create_zoom(inc, itype, notes)
        if zoom_url:
            inc = self.repo.update(inc.id, zoom_url=zoom_url)
        self._add_bookmarks(channel, itype, zoom_url, notes)
        self._set_purpose(inc, notes)
        self._set_topic(inc, notes)
        self._post_kickoff(inc, itype, notes)
        inc = self._schedule_reminder(inc, notes)
        if not (inc.is_private or inc.is_drill):
            self._announce(*messages.announce_message(ident, itype.name, self._severity_name(inc),
                                                      self.config.severity_emoji(inc.severity_slug), inc.lead_id),
                           notes=notes)
        if notes:
            self._post(channel, messages.setup_notes(ident, notes))
        self._dm(user_id, messages.declared_dm(ident, channel))
        self._auto_runbooks(self.repo.get(inc.id), actor)
        inc = self.repo.get(inc.id)
        self._publish(events.DECLARED, inc, actor)
        return inc

    def _auto_runbooks(self, inc, actor: str) -> None:
        if self.runbooks is not None and inc is not None:
            self.runbooks.auto_attach(inc, actor)

    def _create_channel(self, itype: IncidentType, incident_name: str, now: datetime) -> tuple[str, str]:
        base = channel_name(self.config.channel_prefix, now.astimezone(self.config.tz).date(),
                            itype.channel_slug, incident_name, self.config.channel_date_format)
        for n in range(1, 10):
            name = base if n == 1 else numbered(base, n)
            try:
                result = self.slack.conversations_create(name=name, is_private=self.config.private_channels)
                return result["channel"]["id"], name
            except Exception as exc:
                if slack_error(exc) != "name_taken":
                    raise
        raise IncidentError(f"name_taken: {base} and -2 to -9 are all in use")

    def _resolve_users(self, entries: tuple[str, ...], notes: list[str]) -> list[str]:
        out = []
        for entry in entries:
            if "@" not in entry:
                out.append(entry)
                continue
            try:
                out.append(self.slack.users_lookupByEmail(email=entry)["user"]["id"])
            except Exception as exc:
                notes.append(f"No Slack user for {entry} ({slack_error(exc)})")
        return out

    def _expand_groups(self, groups: tuple[str, ...], notes: list[str]) -> list[str]:
        if not groups:
            return []
        handles: dict[str, str] | None = None
        members: list[str] = []
        for group in groups:
            group_id = group if _USER_GROUP_ID.match(group) else None
            if group_id is None:
                if handles is None:
                    try:
                        listing = self.slack.usergroups_list()
                    except Exception as exc:
                        notes.append(f"Could not list Slack user groups ({slack_error(exc)}); they need a paid Slack plan")
                        return members
                    handles = {g.get("handle", "").lower(): g["id"] for g in listing.get("usergroups", [])}
                group_id = handles.get(group.lower())
            if group_id is None:
                notes.append(f"No Slack user group called @{group}")
                continue
            try:
                members += self.slack.usergroups_users_list(usergroup=group_id).get("users", [])
            except Exception as exc:
                notes.append(f"Could not list @{group} ({slack_error(exc)})")
        return members

    def _invite(self, channel: str, itype: IncidentType, declarer: str, notes: list[str], *,
                only_declarer: bool = False) -> None:
        wanted = [declarer]
        if not only_declarer:
            wanted += self._resolve_users(itype.invite_users, notes) + self._expand_groups(itype.invite_groups, notes)
        members = [m for m in dict.fromkeys(wanted) if m and m != self.bot_user_id]
        for i in range(0, len(members), INVITE_BATCH):
            batch = members[i:i + INVITE_BATCH]
            try:
                result = self.slack.conversations_invite(channel=channel, users=",".join(batch), force=True)
            except Exception as exc:
                notes.append(f"Could not invite {', '.join(batch)} ({slack_error(exc)})")
                continue
            for err in result.get("errors") or []:
                notes.append(f"Could not invite {err.get('user', '?')} ({err.get('error', 'failed')})")

    def _create_zoom(self, inc: Incident, itype: IncidentType, notes: list[str]) -> str | None:
        if not (self.zoom and self.config.zoom.enabled and itype.zoom):
            return None
        values = defaultdict(str, identifier=self.identifier(inc), name=inc.name, type=itype.name)
        try:
            return self.zoom.create_meeting(self.config.zoom.topic.format_map(values), user=self.config.zoom.user)["join_url"]
        except Exception as exc:
            notes.append(f"Could not create the Zoom bridge ({exc})")
            return None

    def _add_bookmarks(self, channel: str, itype: IncidentType, zoom_url: str | None, notes: list[str]) -> None:
        links = list(self.config.default_bookmarks) + list(itype.bookmarks)
        if zoom_url:
            links.append(Link("Zoom bridge", zoom_url))
        for link in dict.fromkeys(links):
            try:
                self.slack.bookmarks_add(channel_id=channel, title=link.title, type="link", link=link.url)
            except Exception as exc:
                notes.append(f"Could not bookmark {link.title} ({slack_error(exc)})")

    def _kickoff(self, inc: Incident) -> tuple[str, list[dict]]:
        itype = self.config.incident_type(inc.type_slug)
        assigned = self.repo.roles(inc.id)
        return messages.kickoff_message(
            incident_id=inc.id, identifier=self.identifier(inc), name=inc.name,
            type_name=itype.name if itype else inc.type_slug, severity_name=self._severity_name(inc),
            status_name=self._status_name(inc), lead_id=inc.lead_id, declared_by=inc.declared_by,
            summary=inc.summary, current_status=inc.current_status, next_steps=inc.next_steps,
            next_update=inc.next_update_at, zoom_url=inc.zoom_url, command=self.config.slash_command,
            roles=[(r.name, assigned.get(r.slug)) for r in self.config.roles],
            resolved_after=messages.duration(inc.resolved_at - inc.created_at) if inc.resolved_at else None,
            details=self._details(inc), severity_emoji=self.config.severity_emoji(inc.severity_slug),
            status_emoji=self.config.status_emoji(inc.status_slug), created_at=inc.created_at,
            tasks=self.repo.task_counts(inc.id), update_count=inc.update_count or 0, web_url=self.web_url(inc),
            private=bool(inc.is_private), catch_up=self.config.ai.has("catch_up"),
            forms=any(f.applies(inc) for f in self.config.forms), drill=bool(getattr(inc, "is_drill", False)),
        )

    def web_url(self, inc: Incident) -> str | None:
        web = self.config.web
        return f"{web.public_url}/incidents/{inc.id}" if web.enabled and web.public_url else None

    def _set_purpose(self, inc: Incident, notes: list[str]) -> None:
        if not self.config.set_channel_topic:
            return
        try:
            self.slack.conversations_setPurpose(channel=inc.channel_id,
                                                purpose=messages.clip(f"{self.identifier(inc)}: {inc.name}", 250))
        except Exception as exc:
            notes.append(f"Could not set the channel description ({slack_error(exc)})")

    def _set_topic(self, inc: Incident, notes: list[str] | None = None) -> None:
        """The channel topic shows severity and status at a glance. Only set when
        they change, because Slack posts a line in the channel every time."""
        if not (self.config.set_channel_topic and inc.channel_id):
            return
        topic = messages.channel_topic(
            identifier=self.identifier(inc), severity_name=self._severity_name(inc),
            status_name=self._status_name(inc), severity_emoji=self.config.severity_emoji(inc.severity_slug),
            status_emoji=self.config.status_emoji(inc.status_slug))
        try:
            self.slack.conversations_setTopic(channel=inc.channel_id, topic=topic)
        except Exception as exc:
            if notes is not None:
                notes.append(f"Could not set the channel topic ({slack_error(exc)})")
            else:
                log.warning("%s: could not set the channel topic: %s", self.identifier(inc), slack_error(exc))

    @staticmethod
    def _display(f, value) -> str:
        return fields.display(f, value, escape=messages.escape, mention=messages.mention,
                              slack_date=messages.slack_date)

    def _details(self, inc: Incident, only: set[str] | None = None) -> list[tuple[str, str]]:
        values = inc.custom_fields or {}
        active = fields.active_fields(self.config.custom_fields, inc.type_slug, inc.severity_slug, values)
        return [
            (f.name, self._display(f, values[f.slug]))
            for f in active
            if f.show_on_pinned_message and values.get(f.slug) not in (None, "", [])
            and (only is None or f.slug in only)
        ]

    def _apply_fields(self, before: Incident, changes: dict) -> tuple[dict, list[tuple]]:
        """Merge field changes; returns (new values, [(field, old, new), ...])."""
        merged = fields.apply(before.custom_fields or {}, changes or {})
        return merged, fields.diff(self.config.custom_fields, before.custom_fields or {}, merged)

    def _publish_field_changes(self, inc: Incident, actor: str, diffs: list[tuple]) -> None:
        for f, old, new in diffs:
            self._publish(events.CUSTOM_FIELD_CHANGED, inc, actor,
                          {"field": f.slug, "name": f.name, "from": old, "to": new})

    def _refresh_kickoff(self, inc: Incident) -> None:
        """Edit the pinned message so it shows the incident as it is now."""
        if not (inc.kickoff_ts and inc.channel_id):
            return
        text, blocks = self._kickoff(inc)
        try:
            self.slack.chat_update(channel=inc.channel_id, ts=inc.kickoff_ts, text=text, blocks=blocks)
        except Exception as exc:
            log.warning("%s: could not refresh the pinned message: %s", self.identifier(inc), slack_error(exc))

    def _add_members(self, channel: str | None, users: list[str]) -> list[str]:
        """Invite people who are not in the channel yet. Returns problems, if any."""
        users = [u for u in dict.fromkeys(users) if u and u != self.bot_user_id]
        if not (channel and users):
            return []
        try:
            result = self.slack.conversations_invite(channel=channel, users=",".join(users), force=True)
        except Exception as exc:
            code = slack_error(exc)
            return [] if code == "already_in_channel" else [f"Could not add {', '.join(map(messages.mention, users))} ({code})"]
        return [f"Could not add {messages.mention(e.get('user'))} ({e.get('error', 'failed')})"
                for e in result.get("errors") or [] if e.get("error") != "already_in_channel"]

    def _post_kickoff(self, inc: Incident, itype: IncidentType, notes: list[str]) -> None:
        text, blocks = self._kickoff(inc)
        try:
            ts = self.slack.chat_postMessage(channel=inc.channel_id, text=text, blocks=blocks).get("ts")
        except Exception as exc:
            notes.append(f"Could not post the kickoff message ({slack_error(exc)})")
            return
        self.repo.update(inc.id, kickoff_ts=ts)
        if self.config.pin_kickoff_message and ts:
            try:
                self.slack.pins_add(channel=inc.channel_id, timestamp=ts)
            except Exception as exc:
                notes.append(f"Could not pin the kickoff message ({slack_error(exc)})")

    # ---- update / lead / note / resolve ----------------------------------------

    def _open(self, incident_id: int) -> Incident:
        inc = self.repo.get(incident_id)
        if inc is None:
            raise IncidentError("That incident no longer exists.")
        if not inc.is_open:
            raise IncidentError(f"{self.identifier(inc)} is already resolved.")
        return inc

    def post_update(self, incident_id: int, upd: Update, actor: str) -> Incident:
        now = self.clock()
        before = self._open(incident_id)
        shown = []  # (label, before, after) for the Slack message
        if upd.status_slug != before.status_slug:
            shown.append(("Status", self._status_name(before), self._name(self.config.status, upd.status_slug)))
        if upd.severity_slug != before.severity_slug:
            shown.append(("Severity", self._severity_name(before),
                          self._name(self.config.severity, upd.severity_slug)))
        merged, field_diffs = self._apply_fields(before, upd.custom_fields)
        changes = [f"{label}: {old} → {new}" for label, old, new in shown]
        changes += [f"{f.name}: {fields.plain(old)} → {fields.plain(new)}" for f, old, new in field_diffs]
        shown = [(label, messages.escape(old), messages.escape(new)) for label, old, new in shown]
        shown += [(f.name, self._display(f, old), self._display(f, new)) for f, old, new in field_diffs]
        inc = self.repo.update(
            incident_id, status_slug=upd.status_slug, severity_slug=upd.severity_slug,
            current_status=upd.current_status, next_steps=upd.next_steps, next_update_at=upd.next_update,
            update_count=before.update_count + 1, custom_fields=merged,
        )
        text, blocks = messages.update_message(
            identifier=self.identifier(inc), number=inc.update_count, actor=actor,
            changes=shown,
            status_name=self._status_name(inc), severity_name=self._severity_name(inc),
            current_status=inc.current_status, next_steps=inc.next_steps, next_update=inc.next_update_at,
            severity_emoji=self.config.severity_emoji(inc.severity_slug),
            status_emoji=self.config.status_emoji(inc.status_slug),
        )
        self.slack.chat_postMessage(channel=inc.channel_id, text=text, blocks=blocks)
        notes: list[str] = []
        inc = self._schedule_reminder(inc, notes)
        if notes:
            self._post(inc.channel_id, messages.setup_notes(self.identifier(inc), notes))
        summary = "; ".join(changes) or "No status or severity change"
        self.repo.add_event(incident_id, "update", actor, f"Update #{inc.update_count}. {summary}", now)
        self._refresh_kickoff(inc)
        if upd.status_slug != before.status_slug or upd.severity_slug != before.severity_slug:
            self._set_topic(inc)
        changed = {}
        if before.status_slug != inc.status_slug:
            changed["status"] = {"from": before.status_slug, "to": inc.status_slug}
        if before.severity_slug != inc.severity_slug:
            changed["severity"] = {"from": before.severity_slug, "to": inc.severity_slug}
        if field_diffs:
            changed["custom_fields"] = {f.slug: {"from": old, "to": new} for f, old, new in field_diffs}
        self._publish(events.UPDATED, inc, actor, {"update_number": inc.update_count, "changes": changed})
        if "status" in changed:
            self._publish(events.STATUS_CHANGED, inc, actor, changed["status"])
        if "severity" in changed:
            self._publish(events.SEVERITY_CHANGED, inc, actor, changed["severity"])
            if inc.is_open:
                self._auto_runbooks(inc, actor)
        self._publish_field_changes(inc, actor, field_diffs)
        return inc

    def set_lead(self, incident_id: int, lead_id: str, actor: str) -> Incident:
        inc = self._open(incident_id)
        if lead_id == self.bot_user_id:
            raise IncidentError("The bot cannot lead an incident.")
        if inc.lead_id == lead_id:
            raise IncidentError(f"{messages.mention(lead_id)} is already the lead.")
        problems = self._add_members(inc.channel_id, [lead_id])
        if problems:
            raise IncidentError(problems[0])
        previous = inc.lead_id
        inc = self.repo.update(incident_id, lead_id=lead_id)
        self._post(inc.channel_id, messages.lead_message(self.identifier(inc), lead_id, actor))
        self.repo.add_event(incident_id, "lead", actor, f"Lead handed to {messages.mention(lead_id)}", self.clock())
        self._refresh_kickoff(inc)
        self._publish(events.LEAD_CHANGED, inc, actor, {"from": previous, "to": lead_id})
        return inc

    def assign_roles(self, incident_id: int, assignments: dict[str, str | None], actor: str) -> Incident:
        """assignments: {'lead': user, '<role slug>': user or None}. The lead cannot be cleared."""
        inc = self._open(incident_id)
        if self.bot_user_id and self.bot_user_id in assignments.values():
            raise IncidentError("The bot cannot hold an incident role.")
        current = self.repo.roles(incident_id)
        changes, newcomers = [], []
        lead = assignments.get("lead") or inc.lead_id
        if lead != inc.lead_id:
            changes.append(f"Incident Lead: {messages.mention(inc.lead_id)} → {messages.mention(lead)}")
            newcomers.append(lead)
        changed_roles = {}
        for role in self.config.roles:
            new, old = assignments.get(role.slug), current.get(role.slug)
            if new != old:
                changes.append(f"{role.name}: {messages.mention(old)} → {messages.mention(new)}")
                changed_roles[role.slug] = new
                if new:
                    newcomers.append(new)
        if not changes:
            raise IncidentError("No roles changed.")
        problems = self._add_members(inc.channel_id, newcomers)
        previous_lead = inc.lead_id
        if lead != inc.lead_id:
            inc = self.repo.update(incident_id, lead_id=lead)
        for slug, user in changed_roles.items():
            self.repo.set_role(incident_id, slug, user)
        self._post(inc.channel_id, messages.roles_message(self.identifier(inc), changes + problems, actor))
        self.repo.add_event(incident_id, "roles", actor, "; ".join(changes), self.clock())
        self._refresh_kickoff(inc)
        if changed_roles:
            self._publish(events.ROLES_CHANGED, inc, actor, {"changes": {
                slug: {"from": current.get(slug), "to": user} for slug, user in changed_roles.items()}})
        if lead != previous_lead:
            self._publish(events.LEAD_CHANGED, inc, actor, {"from": previous_lead, "to": lead})
        return inc

    def set_field(self, incident_id: int, slug: str, value, actor: str) -> Incident:
        """Set one custom field outside the forms (used by workflows). None clears it."""
        f = self.config.custom_field(slug)
        if f is None:
            raise IncidentError(f"There is no custom field called {slug!r}.")
        inc = self.repo.get(incident_id)
        if inc is None:
            raise IncidentError("That incident no longer exists.")
        try:
            coerced = fields.coerce(f, value)
        except fields.FieldError as exc:
            raise IncidentError(f"{f.name} {exc}") from None
        merged, diffs = self._apply_fields(inc, {slug: coerced})
        if not diffs:
            return inc
        inc = self.repo.update(incident_id, custom_fields=merged)
        _, old, new = diffs[0]
        self.repo.add_event(incident_id, "field", actor, f"{f.name}: {fields.plain(old)} → {fields.plain(new)}",
                            self.clock())
        self._refresh_kickoff(inc)
        self._publish_field_changes(inc, actor, diffs)
        return inc

    def roles(self, incident_id: int) -> dict[str, str]:
        return self.repo.roles(incident_id)

    def add_note(self, incident_id: int, text: str, actor: str) -> None:
        inc = self.repo.get(incident_id)
        if inc is None:
            raise IncidentError("That incident no longer exists.")
        self.repo.add_event(incident_id, "note", actor, text, self.clock())
        self._publish(events.NOTE_ADDED, inc, actor, {"text": text})

    def resolve(self, incident_id: int, resolution: str, actor: str, custom_fields: dict | None = None) -> Incident:
        """custom_fields: changes from the resolve form (slug -> value, None clears)."""
        now = self.clock()
        inc = self._open(incident_id)
        self._cancel_reminder(inc)
        merged, field_diffs = self._apply_fields(inc, custom_fields)
        inc = self.repo.update(incident_id, status_slug=RESOLVED.slug, resolved_at=now, resolution=resolution,
                               reminder_id=None, custom_fields=merged)
        self._publish_field_changes(inc, actor, field_diffs)
        took = now - inc.created_at
        on_resolve = {f.slug for f in self.config.custom_fields if "resolve" in f.forms}
        text, blocks = messages.resolve_message(
            identifier=self.identifier(inc), name=inc.name, actor=actor, took=took, resolution=resolution,
            update_count=inc.update_count or 0, tasks=self.repo.task_counts(inc.id),
            severity_name=self._severity_name(inc), web_url=self.web_url(inc),
            details=self._details(inc, only=on_resolve))
        self.slack.chat_postMessage(channel=inc.channel_id, text=text, blocks=blocks)
        self.repo.add_event(incident_id, "resolved", actor, f"Resolved: {resolution}" if resolution else "Resolved", now)
        self._refresh_kickoff(inc)
        self._set_topic(inc)
        self._publish(events.RESOLVED, inc, actor, {"resolution": resolution,
                                                    "duration_seconds": int(took.total_seconds())})
        if not (inc.is_private or inc.is_drill):
            self._announce(messages.announce_resolved_text(self.identifier(inc), took))
        if self.retros is not None:
            try:
                self.retros.offer(inc)
            except Exception:
                log.exception("%s: could not offer a retrospective", self.identifier(inc))
        return inc

    def mark_update_overdue(self, incident_id: int) -> None:
        """Called by the scheduler once per missed update."""
        inc = self.repo.get(incident_id)
        if inc is None or not inc.is_open or inc.next_update_at is None:
            return
        now = self.clock()
        late = int((now - inc.next_update_at).total_seconds() // 60)
        self.repo.add_event(inc.id, "overdue", "scheduler", f"Update overdue by {late} minutes", now)
        self._post(inc.channel_id, messages.overdue_text(self.identifier(inc), inc.lead_id, inc.next_update_at,
                                                         self.config.slash_command))
        self._publish(events.UPDATE_OVERDUE, inc, "scheduler",
                      {"due_at": events._iso(inc.next_update_at), "minutes_late": late})

    # ---- tasks ------------------------------------------------------------------

    def add_task(self, incident_id: int, title: str, actor: str, *, assignee: str | None = None,
                 due_at: datetime | None = None) -> Task:
        """Tasks can be added after an incident is resolved: follow-ups outlive the incident."""
        title = " ".join((title or "").split())
        if not title:
            raise IncidentError("A task needs a title.")
        if len(title) > 300:
            raise IncidentError("Task titles can be at most 300 characters.")
        if assignee and assignee == self.bot_user_id:
            raise IncidentError("The bot cannot be assigned a task.")
        inc = self.repo.get(incident_id)
        if inc is None:
            raise IncidentError("That incident no longer exists.")
        now = self.clock()
        if due_at is not None:  # stored as UTC (SQLite keeps no offset)
            due_at = due_at.astimezone(timezone.utc)
        task = self.repo.add_task(incident_id=incident_id, title=title, assignee=assignee, due_at=due_at,
                                  created_by=actor, at=now)
        text = f"Task added: {title}" + (f" (assigned to {messages.mention(assignee)})" if assignee else "")
        self.repo.add_event(incident_id, "task", actor, text, now)
        if inc.channel_id:
            if assignee and inc.is_open:
                for problem in self._add_members(inc.channel_id, [assignee]):
                    self._post(inc.channel_id, f":warning: {problem}")
            self._post(inc.channel_id, *messages.task_created_message(self.identifier(inc), task, actor))
        self._refresh_kickoff(inc)
        self._publish(events.TASK_CREATED, inc, actor, {"task": task_dict(task)})
        return task

    def set_task_done(self, task_id: int, done: bool, actor: str) -> Task:
        task = self.repo.task(task_id)
        if task is None:
            raise IncidentError("That task no longer exists.")
        if task.is_done == done:
            return task
        now = self.clock()
        task = self.repo.update_task(task_id, done_at=now if done else None, done_by=actor if done else None)
        inc = self.repo.get(task.incident_id)
        verb = "Task done" if done else "Task reopened"
        self.repo.add_event(task.incident_id, "task_done" if done else "task", actor, f"{verb}: {task.title}", now)
        if inc.channel_id and done:
            self._post(inc.channel_id, messages.task_done_message(task, actor))
        self._refresh_kickoff(inc)
        self._publish(events.TASK_COMPLETED if done else events.TASK_REOPENED, inc, actor, {"task": task_dict(task)})
        return task

    def set_tasks_done(self, incident_id: int, done_ids: set[int], shown_ids: set[int], actor: str) -> int:
        """From the tasks form: among the tasks the form showed, exactly done_ids are done."""
        changed = 0
        for task in self.repo.tasks(incident_id):
            if task.id in shown_ids and task.is_done != (task.id in done_ids):
                self.set_task_done(task.id, task.id in done_ids, actor)
                changed += 1
        return changed

    def tasks_text(self, incident_id: int) -> str:
        inc = self.repo.get(incident_id)
        return messages.tasks_text(self.identifier(inc), self.repo.tasks(incident_id))

    def timeline(self, incident_id: int) -> str:
        inc = self.repo.get(incident_id)
        return messages.timeline_text(self.identifier(inc), self.repo.events(incident_id))

    # ---- reminders ------------------------------------------------------------

    def _schedule_reminder(self, inc: Incident, notes: list[str]) -> Incident:
        """Keep one reminder per incident, matching its next update time."""
        self._cancel_reminder(inc)
        reminder_id = None
        if inc.next_update_at and inc.channel_id:
            post_at = inc.next_update_at - timedelta(minutes=self.config.reminder_minutes_before)
            now = self.clock()
            if post_at <= now + timedelta(minutes=1):
                notes.append("The next update is due too soon for a reminder.")
            elif post_at > now + SCHEDULE_LIMIT:
                notes.append("The next update is more than 120 days away, so no reminder was scheduled.")
            else:
                text, blocks = messages.reminder_message(
                    self.identifier(inc), inc.lead_id, self.config.slash_command, inc.id,
                    self.config.reminder_minutes_before)
                try:
                    reminder_id = self.slack.chat_scheduleMessage(
                        channel=inc.channel_id, post_at=int(post_at.timestamp()), text=text, blocks=blocks,
                    )["scheduled_message_id"]
                except Exception as exc:
                    notes.append(f"Could not schedule the update reminder ({slack_error(exc)})")
        return self.repo.update(inc.id, reminder_id=reminder_id)

    def _cancel_reminder(self, inc: Incident) -> None:
        if not (inc.reminder_id and inc.channel_id):
            return
        try:
            self.slack.chat_deleteScheduledMessage(channel=inc.channel_id, scheduled_message_id=inc.reminder_id)
        except Exception as exc:  # already sent, or already deleted
            log.info("%s: could not delete reminder: %s", self.identifier(inc), slack_error(exc))

    # ---- helpers --------------------------------------------------------------

    @staticmethod
    def _name(lookup, slug: str) -> str:
        found = lookup(slug)
        return found.name if found else slug

    def _status_name(self, inc: Incident) -> str:
        return self._name(self.config.status, inc.status_slug)

    def _severity_name(self, inc: Incident) -> str:
        return self._name(self.config.severity, inc.severity_slug)

    def _post(self, channel: str | None, text: str, blocks: list | None = None) -> None:
        if not channel:
            return
        try:
            kwargs = {"blocks": blocks} if blocks else {}
            self.slack.chat_postMessage(channel=channel, text=text, **kwargs)
        except Exception as exc:
            log.warning("Could not post to %s: %s", channel, slack_error(exc))

    def _dm(self, user_id: str, text: str) -> None:
        self._post(user_id, text)

    def _announce(self, text: str, blocks: list | None = None, *, notes: list[str] | None = None) -> None:
        if not self.config.announce_channel:
            return
        try:
            kwargs = {"blocks": blocks} if blocks else {}
            self.slack.chat_postMessage(channel=self.config.announce_channel, text=text, **kwargs)
        except Exception as exc:
            if notes is not None:
                notes.append(f"Could not announce in the announcement channel ({slack_error(exc)})")
            else:
                log.warning("Could not announce in the announcement channel: %s", slack_error(exc))
