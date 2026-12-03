"""Retrospectives in the incident channel.

When an incident is resolved, the channel is asked whether to run a
retrospective (or one starts by itself for the severities listed in
retrospectives.required_for). Running one:

1. collecting: a card in the channel asks the configured questions; anyone
   in the channel adds or edits their answers through a form;
2. review: when the facilitator finishes, or the collection window closes,
   the answers are summarized (by the AI assistant if it is on, otherwise
   by grouping the answers) and follow-ups are proposed;
3. complete: the facilitator edits the proposed follow-ups and creates them
   as tasks, or closes the retro without any.

Skipping a retro asks for a reason, which is kept on the timeline."""

from __future__ import annotations

import logging
from datetime import datetime, timedelta

from . import events, messages
from .service import IncidentError

log = logging.getLogger(__name__)

RETRO_PREFIX = "fr_retro_"
START, SKIP, ANSWER, FINISH, FOLLOW_UPS, CLOSE = (
    "fr_retro_start", "fr_retro_skip", "fr_retro_answer", "fr_retro_finish", "fr_retro_followups", "fr_retro_close")
SKIP_VIEW, ANSWER_VIEW, FOLLOW_UPS_VIEW = "fr_retro_skip_view", "fr_retro_answer_view", "fr_retro_followups_view"
MAX_FOLLOW_UPS = 15


def _button(text, action_id, value, style=None):
    b = {"type": "button", "action_id": action_id, "value": str(value),
         "text": {"type": "plain_text", "text": text, "emoji": True}}
    if style:
        b["style"] = style
    return b


def _section(text):
    return {"type": "section", "text": {"type": "mrkdwn", "text": messages.clip(text)}}


def _context(text):
    return {"type": "context", "elements": [{"type": "mrkdwn", "text": messages.clip(text)}]}


def _modal(callback_id, title, submit, blocks, metadata):
    return {"type": "modal", "callback_id": callback_id, "private_metadata": str(metadata),
            "title": {"type": "plain_text", "text": title}, "submit": {"type": "plain_text", "text": submit},
            "close": {"type": "plain_text", "text": "Cancel"}, "blocks": blocks}


def _input(block_id, label, *, initial="", multiline=True, optional=True, max_length=1500, hint=None):
    element = {"type": "plain_text_input", "action_id": "value", "multiline": multiline, "max_length": max_length}
    if initial:
        element["initial_value"] = initial[:max_length]
    block = {"type": "input", "block_id": block_id, "optional": optional, "element": element,
             "label": {"type": "plain_text", "text": label[:150]}}
    if hint:
        block["hint"] = {"type": "plain_text", "text": hint}
    return block


def _text(values: dict, block_id: str) -> str:
    return (((values or {}).get(block_id) or {}).get("value") or {}).get("value") or ""


class RetroFlow:
    def __init__(self, service, assistant=None):
        self.service = service
        self.assistant = assistant
        self._names: dict[str, str] = {}

    # ---- helpers -------------------------------------------------------------------------

    @property
    def repo(self):
        return self.service.repo

    @property
    def settings(self):
        return self.service.config.retrospectives

    def now(self) -> datetime:
        return self.service.clock()

    def name(self, user_id: str) -> str:
        """Display name for AI text (never an @mention, so summaries do not ping people)."""
        if user_id not in self._names:
            name = user_id
            try:
                user = self.service.slack.users_info(user=user_id)["user"]
                name = (user.get("profile", {}).get("display_name") or user.get("real_name") or user_id)
            except Exception:
                pass
            self._names[user_id] = name
        return self._names[user_id]

    def participants(self, inc) -> list[str]:
        people = [inc.lead_id, inc.declared_by, *self.repo.roles(inc.id).values(),
                  *(t.assignee for t in self.repo.tasks(inc.id))]
        return [p for p in dict.fromkeys(people) if p and p[:1] in "UW" and p != self.service.bot_user_id]

    def can_run(self, inc, retro, user_id: str) -> bool:
        return user_id in {inc.lead_id, inc.declared_by, retro.facilitator, *self.repo.roles(inc.id).values()}

    def _incident(self, incident_id: int):
        inc = self.repo.get(incident_id)
        if inc is None:
            raise IncidentError("That incident no longer exists.")
        return inc

    def _retro(self, retro_id: int):
        retro = self.repo.retro(retro_id)
        if retro is None:
            raise IncidentError("That retrospective no longer exists.")
        return retro, self._incident(retro.incident_id)

    def _event(self, inc, kind: str, actor, text: str) -> None:
        self.repo.add_event(inc.id, "retro", actor, text, self.now())

    # ---- offer, start, skip -----------------------------------------------------------------

    def offer(self, inc) -> None:
        """Called when an incident is resolved."""
        if self.repo.retro_for(inc.id) is not None or not inc.channel_id:
            return
        if inc.severity_slug in self.settings.required_for:
            self.start(inc.id, inc.lead_id, automatic=True)
            return
        if not self.settings.ask_on_resolve:
            return
        retro = self.repo.add_retro(incident_id=inc.id, status="offered", facilitator=inc.lead_id,
                                    skipped_reason="", summary={}, created_at=self.now())
        ident = self.service.identifier(inc)
        text = f"Run a retrospective for {ident}?"
        blocks = [
            _section(f":mag: *Run a retrospective for {ident}?*\nEveryone involved answers a few questions here "
                     f"in the channel over the next {self.settings.collect_hours} hours; the answers are then "
                     "summarized into follow-ups."),
            {"type": "actions", "elements": [_button("Start retrospective", START, inc.id, "primary"),
                                             _button("Not needed", SKIP, inc.id)]},
        ]
        try:
            ts = self.service.slack.chat_postMessage(channel=inc.channel_id, text=text, blocks=blocks).get("ts")
            self.repo.update_retro(retro.id, summary={"offer_ts": ts})
        except Exception as exc:
            log.warning("%s: could not offer a retrospective: %s", ident, exc)

    def start(self, incident_id: int, actor: str, automatic: bool = False):
        inc = self._incident(incident_id)
        retro = self.repo.retro_for(inc.id)
        if retro is not None and retro.status not in ("offered",):
            raise IncidentError(f"The retrospective for {self.service.identifier(inc)} is already "
                                f"{retro.status}.")
        now = self.now()
        fields = dict(status="collecting", started_by=actor, started_at=now,
                      due_at=now + timedelta(hours=self.settings.collect_hours), facilitator=inc.lead_id)
        if retro is None:
            retro = self.repo.add_retro(incident_id=inc.id, skipped_reason="", summary={}, created_at=now, **fields)
        else:
            retro = self.repo.update_retro(retro.id, **fields)
        self._close_offer(inc, retro, f":mag: Retrospective started by {messages.mention(actor)}.")
        people = " ".join(messages.mention(p) for p in self.participants(inc))
        intro = ("Started automatically for this severity. " if automatic else "") + \
            (f"{people}: please add your input." if people else "Everyone involved: please add your input.")
        text, blocks = self._card(inc, retro, [])
        try:
            ts = self.service.slack.chat_postMessage(channel=inc.channel_id, text=text, blocks=blocks).get("ts")
            retro = self.repo.update_retro(retro.id, card_ts=ts)
            self.service._post(inc.channel_id, intro)
        except Exception as exc:
            log.warning("%s: could not post the retrospective: %s", self.service.identifier(inc), exc)
        self._event(inc, "retro", actor, f"Retrospective started; input open until {retro.due_at:%Y-%m-%d %H:%M} UTC")
        self.service._publish(events.RETRO_STARTED, inc, actor, {"retro_id": retro.id, "automatic": automatic,
                                                                 "due_at": events._iso(retro.due_at)})
        return retro

    def skip(self, incident_id: int, actor: str, reason: str):
        inc = self._incident(incident_id)
        reason = " ".join((reason or "").split())[:300]
        if not reason:
            raise IncidentError("Say briefly why no retrospective is needed.")
        retro = self.repo.retro_for(inc.id)
        if retro is not None and retro.status != "offered":
            raise IncidentError(f"The retrospective is already {retro.status}.")
        now = self.now()
        if retro is None:
            retro = self.repo.add_retro(incident_id=inc.id, status="skipped", facilitator=inc.lead_id, summary={},
                                        skipped_reason=reason, closed_at=now, created_at=now)
        else:
            retro = self.repo.update_retro(retro.id, status="skipped", skipped_reason=reason, closed_at=now)
        self._close_offer(inc, retro, f":fast_forward: No retrospective ({messages.mention(actor)}): "
                                      f"{messages.escape(reason)}")
        self._event(inc, "retro", actor, f"No retrospective: {reason}")
        self.service._publish(events.RETRO_SKIPPED, inc, actor, {"retro_id": retro.id, "reason": reason})
        return retro

    def _close_offer(self, inc, retro, text: str) -> None:
        ts = (retro.summary or {}).get("offer_ts")
        if ts and inc.channel_id:
            try:
                self.service.slack.chat_update(channel=inc.channel_id, ts=ts, text=text, blocks=[_section(text)])
            except Exception as exc:
                log.info("Could not update the retrospective offer: %s", exc)

    # ---- collecting ---------------------------------------------------------------------------

    def _card(self, inc, retro, responses) -> tuple[str, list[dict]]:
        ident = self.service.identifier(inc)
        text = f"Retrospective for {ident}"
        questions = "\n".join(f"• {messages.escape(q.prompt)}" for q in self.settings.questions)
        blocks = [{"type": "header", "text": {"type": "plain_text", "text": f"Retrospective: {ident}"[:150]}}]
        if retro.status == "collecting":
            blocks.append(_section(f"Share what you saw and what we should change. Input is open until "
                                   f"{messages.slack_date(retro.due_at)}.\n{questions}"))
        who = ", ".join(messages.mention(r.user_id) for r in responses)
        blocks.append(_context(f":speech_balloon: {len(responses)} response{'s' if len(responses) != 1 else ''}"
                               + (f" from {who}" if who else "") +
                               f"  ·  facilitator {messages.mention(retro.facilitator)}"))
        if retro.status == "collecting":
            blocks.append({"type": "actions", "elements": [
                _button("Add my input", ANSWER, retro.id, "primary"),
                _button("Finish and summarize", FINISH, retro.id)]})
        elif retro.status == "review":
            blocks.append(_context(":hourglass: Input closed. The summary and proposed follow-ups are below."))
        elif retro.status == "complete":
            blocks.append(_context(":white_check_mark: Retrospective complete."))
        return text, blocks

    def _refresh(self, inc, retro) -> None:
        if not (retro.card_ts and inc.channel_id):
            return
        text, blocks = self._card(inc, retro, self.repo.retro_responses(retro.id))
        try:
            self.service.slack.chat_update(channel=inc.channel_id, ts=retro.card_ts, text=text, blocks=blocks)
        except Exception as exc:
            log.info("Could not refresh the retrospective card: %s", exc)

    def answer_form(self, retro_id: int, user_id: str) -> dict:
        retro, inc = self._retro(retro_id)
        if retro.status != "collecting":
            raise IncidentError("Input for this retrospective is closed.")
        mine = next((r.answers for r in self.repo.retro_responses(retro.id) if r.user_id == user_id), {})
        blocks = [_input(f"q_{q.slug}", q.prompt, initial=mine.get(q.slug, "")) for q in self.settings.questions]
        blocks.append(_context("The incident team can see your answers. You can edit them until input closes."))
        return _modal(ANSWER_VIEW, "Retrospective", "Save", blocks, retro.id)

    def answer(self, retro_id: int, user_id: str, values: dict) -> None:
        retro, inc = self._retro(retro_id)
        if retro.status != "collecting":
            raise IncidentError("Input for this retrospective is closed.")
        answers = {q.slug: _text(values, f"q_{q.slug}").strip()[:1500] for q in self.settings.questions}
        if not any(answers.values()):
            raise IncidentError("Answer at least one question.")
        self.repo.save_retro_response(retro.id, user_id, answers, self.now())
        self._refresh(inc, retro)

    # ---- review and completion ------------------------------------------------------------------

    def _grouped(self, responses) -> dict:
        """The summary without AI: the answers grouped by question, last question as follow-ups."""
        qs = self.settings.questions
        def collect(slug):
            out = []
            for r in responses:
                for line in str((r.answers or {}).get(slug, "")).splitlines():
                    line = line.strip(" -•*\t")
                    if line and line not in out:
                        out.append(line[:300])
            return out
        return {"summary": f"{len(responses)} people answered.", "ai": False,
                "went_well": collect(qs[0].slug), "to_improve": collect(qs[1].slug) if len(qs) > 1 else [],
                "proposed_follow_ups": collect(qs[-1].slug)[:MAX_FOLLOW_UPS]}

    def finish(self, retro_id: int, actor: str):
        retro, inc = self._retro(retro_id)
        if retro.status != "collecting":
            raise IncidentError(f"The retrospective is already {retro.status}.")
        if actor != "scheduler" and not self.can_run(inc, retro, actor):
            raise IncidentError("Only the incident lead, the facilitator or someone with a role can finish it.")
        responses = self.repo.retro_responses(retro.id)
        summary, note = self._grouped(responses), ""
        if self.assistant is not None and responses:
            ok, why = self.assistant.allowed(inc, "retro_summary")
            if ok:
                from .ai import AiError
                from .events import incident_dict

                try:
                    summary = self.assistant.retro_summary(
                        inc, incident_dict(inc, self.service.config, self.repo.roles(inc.id)),
                        self.repo.events(inc.id), self.settings.questions, responses)
                except AiError as exc:
                    note = f"The AI summary was not available ({exc}), so the answers are grouped instead."
        summary["offer_ts"] = (retro.summary or {}).get("offer_ts")
        retro = self.repo.update_retro(retro.id, status="review", summary=summary)
        self._refresh(inc, retro)
        self._post_review(inc, retro, summary, len(responses), note)
        self._event(inc, "retro", actor, f"Retrospective input closed with {len(responses)} responses")
        return retro

    def _post_review(self, inc, retro, summary: dict, count: int, note: str) -> None:
        def bullets(items):
            return "\n".join(f"• {messages.escape(i)}" for i in items) or "_Nothing recorded._"
        follow_ups = summary.get("proposed_follow_ups") or []
        label = (":robot_face: Drafted by AI from the timeline and " if summary.get("ai") else "Grouped from ") + \
            f"{count} response{'s' if count != 1 else ''}. Check it before relying on it."
        blocks = [
            _section(f":memo: *Retrospective summary*\n{messages.escape(summary.get('summary', ''))}"),
            _context(label),
            _section(f"*Went well*\n{bullets(summary.get('went_well', []))}"),
            _section(f"*To improve*\n{bullets(summary.get('to_improve', []))}"),
            _section("*Proposed follow-ups*\n" + ("\n".join(f"{i}. {messages.escape(t)}"
                                                         for i, t in enumerate(follow_ups, 1)) or "_None proposed._")),
        ]
        if note:
            blocks.append(_context(f":warning: {messages.escape(note)}"))
        blocks.append({"type": "actions", "elements": [
            _button("Review and create follow-ups", FOLLOW_UPS, retro.id, "primary"),
            _button("Close without follow-ups", CLOSE, retro.id)]})
        blocks.append(_context(f"{messages.mention(retro.facilitator)} edits the list before anything is created."))
        self.service._post(inc.channel_id, f"Retrospective summary for {self.service.identifier(inc)}", blocks)

    def follow_ups_form(self, retro_id: int, user_id: str) -> dict:
        retro, inc = self._retro(retro_id)
        if retro.status != "review":
            raise IncidentError(f"The retrospective is {retro.status}.")
        if not self.can_run(inc, retro, user_id):
            raise IncidentError("Only the incident lead, the facilitator or someone with a role can do this.")
        proposed = "\n".join((retro.summary or {}).get("proposed_follow_ups") or [])
        return _modal(FOLLOW_UPS_VIEW, "Create follow-ups", "Create", [
            _input("follow_ups", "Follow-ups", initial=proposed, optional=True, max_length=3000,
                   hint="One per line. Each becomes a task; assign owners and due dates with the Tasks button."),
        ], retro.id)

    def complete(self, retro_id: int, actor: str, titles: list[str]):
        retro, inc = self._retro(retro_id)
        if retro.status != "review":
            raise IncidentError(f"The retrospective is {retro.status}.")
        if not self.can_run(inc, retro, actor):
            raise IncidentError("Only the incident lead, the facilitator or someone with a role can do this.")
        titles = [" ".join(t.split())[:300] for t in titles if t.strip()][:MAX_FOLLOW_UPS]
        created = [self.service.add_task(inc.id, t, actor) for t in titles]
        retro = self.repo.update_retro(retro.id, status="complete", closed_at=self.now())
        self._refresh(inc, retro)
        self.service._post(inc.channel_id, ":white_check_mark: Retrospective complete"
                                           + (f"; {len(created)} follow-up{'s' if len(created) != 1 else ''} created."
                                              if created else "."))
        self._event(inc, "retro", actor, f"Retrospective complete; {len(created)} follow-ups created")
        self.service._publish(events.RETRO_COMPLETED, inc, actor, {
            "retro_id": retro.id, "responses": len(self.repo.retro_responses(retro.id)),
            "follow_ups": [t.id for t in created]})
        return retro

    # ---- time-based ---------------------------------------------------------------------------

    def tick(self) -> list[tuple[str, int]]:
        """Reminders and closing collection windows. Called by the scheduler."""
        now, did = self.now(), []
        for retro in self.repo.retros(statuses=("collecting",)):
            try:
                inc = self._incident(retro.incident_id)
                if now >= retro.due_at:
                    self.finish(retro.id, "scheduler")
                    did.append(("finished", retro.id))
                elif retro.reminded_at is None and \
                        now >= retro.started_at + timedelta(hours=self.settings.remind_after_hours):
                    answered = {r.user_id for r in self.repo.retro_responses(retro.id)}
                    waiting = [p for p in self.participants(inc) if p not in answered]
                    if waiting:
                        self.service._post(inc.channel_id, ":mag: Retrospective input closes "
                                           f"{messages.slack_date(retro.due_at)}. Still waiting on "
                                           + ", ".join(messages.mention(p) for p in waiting) + ".")
                    self.repo.update_retro(retro.id, reminded_at=now)
                    did.append(("reminded", retro.id))
            except Exception:
                log.exception("Retrospective %s: scheduled step failed", retro.id)
        return did
