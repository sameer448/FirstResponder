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
from .db import Incident, Repository
from .forms import Declaration, Update
from .naming import channel_name, numbered

log = logging.getLogger(__name__)

SCHEDULE_LIMIT = timedelta(days=120)  # chat.scheduleMessage refuses anything later
INVITE_BATCH = 1000
_USER_GROUP_ID = re.compile(r"^S[A-Z0-9]{6,}$")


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
        )
        ident = self.identifier(inc)
        self.repo.add_event(inc.id, "declared", actor, f"Declared {ident}: {decl.name}", now)
        # incident.declared is published once setup is finished (below), so
        # webhooks and workflows see the incident with its channel, bridge and
        # kickoff message already in place.

        try:
            channel, name = self._create_channel(itype, decl.name, now)
        except Exception as exc:
            reason = slack_error(exc)
            log.error("%s: could not create the channel: %s", ident, reason)
            self.repo.add_event(inc.id, "error", None, f"Could not create the Slack channel: {reason}", now)
            self._dm(user_id, f"{ident} was recorded, but its Slack channel could not be created ({reason}).")
            self._publish(events.DECLARED, inc, actor)
            return inc
        inc = self.repo.update(inc.id, channel_id=channel, channel_name=name)
        self._publish(events.CHANNEL_CREATED, inc, actor, {"channel_id": channel, "channel_name": name})

        notes: list[str] = []
        self._invite(channel, itype, user_id, notes)
        zoom_url = self._create_zoom(inc, itype, notes)
        if zoom_url:
            inc = self.repo.update(inc.id, zoom_url=zoom_url)
        self._add_bookmarks(channel, itype, zoom_url, notes)
        self._post_kickoff(inc, itype, notes)
        inc = self._schedule_reminder(inc, notes)
        self._announce(messages.announce_text(ident, itype.name, self._severity_name(inc), inc.lead_id), notes)
        if notes:
            self._post(channel, messages.setup_notes(ident, notes))
        self._dm(user_id, f"{ident} is declared. Your incident channel is <#{channel}>.")
        inc = self.repo.get(inc.id)
        self._publish(events.DECLARED, inc, actor)
        return inc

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

    def _invite(self, channel: str, itype: IncidentType, declarer: str, notes: list[str]) -> None:
        wanted = [declarer] + self._resolve_users(itype.invite_users, notes) + self._expand_groups(itype.invite_groups, notes)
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
            details=self._details(inc),
        )

    def _details(self, inc: Incident) -> list[tuple[str, str]]:
        values = inc.custom_fields or {}
        active = fields.active_fields(self.config.custom_fields, inc.type_slug, inc.severity_slug, values)
        return [
            (f.name, fields.display(f, values[f.slug], escape=messages.escape, mention=messages.mention,
                                    slack_date=messages.slack_date))
            for f in active
            if f.show_on_pinned_message and values.get(f.slug) not in (None, "", [])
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
        changes = []
        if upd.status_slug != before.status_slug:
            changes.append(f"Status: {self._status_name(before)} → {self._name(self.config.status, upd.status_slug)}")
        if upd.severity_slug != before.severity_slug:
            changes.append(f"Severity: {self._severity_name(before)} → {self._name(self.config.severity, upd.severity_slug)}")
        merged, field_diffs = self._apply_fields(before, upd.custom_fields)
        changes += [f"{f.name}: {fields.plain(old)} → {fields.plain(new)}" for f, old, new in field_diffs]
        inc = self.repo.update(
            incident_id, status_slug=upd.status_slug, severity_slug=upd.severity_slug,
            current_status=upd.current_status, next_steps=upd.next_steps, next_update_at=upd.next_update,
            update_count=before.update_count + 1, custom_fields=merged,
        )
        text, blocks = messages.update_message(
            identifier=self.identifier(inc), number=inc.update_count, actor=actor, changes=changes,
            status_name=self._status_name(inc), severity_name=self._severity_name(inc),
            current_status=inc.current_status, next_steps=inc.next_steps, next_update=inc.next_update_at,
        )
        self.slack.chat_postMessage(channel=inc.channel_id, text=text, blocks=blocks)
        notes: list[str] = []
        inc = self._schedule_reminder(inc, notes)
        if notes:
            self._post(inc.channel_id, messages.setup_notes(self.identifier(inc), notes))
        summary = "; ".join(changes) or "No status or severity change"
        self.repo.add_event(incident_id, "update", actor, f"Update #{inc.update_count}. {summary}", now)
        self._refresh_kickoff(inc)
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
        text, blocks = messages.resolve_message(identifier=self.identifier(inc), actor=actor, took=took,
                                                resolution=resolution)
        self.slack.chat_postMessage(channel=inc.channel_id, text=text, blocks=blocks)
        self.repo.add_event(incident_id, "resolved", actor, f"Resolved: {resolution}" if resolution else "Resolved", now)
        self._refresh_kickoff(inc)
        self._publish(events.RESOLVED, inc, actor, {"resolution": resolution,
                                                    "duration_seconds": int(took.total_seconds())})
        self._announce(messages.announce_resolved_text(self.identifier(inc), took), [])
        return inc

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
                try:
                    reminder_id = self.slack.chat_scheduleMessage(
                        channel=inc.channel_id, post_at=int(post_at.timestamp()),
                        text=messages.reminder_text(self.identifier(inc), inc.lead_id, self.config.slash_command),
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

    def _post(self, channel: str | None, text: str) -> None:
        if not channel:
            return
        try:
            self.slack.chat_postMessage(channel=channel, text=text)
        except Exception as exc:
            log.warning("Could not post to %s: %s", channel, slack_error(exc))

    def _dm(self, user_id: str, text: str) -> None:
        self._post(user_id, text)

    def _announce(self, text: str, notes: list[str]) -> None:
        if not self.config.announce_channel:
            return
        try:
            self.slack.chat_postMessage(channel=self.config.announce_channel, text=text)
        except Exception as exc:
            notes.append(f"Could not announce in the announcement channel ({slack_error(exc)})")
