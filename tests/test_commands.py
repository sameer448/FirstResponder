import unittest
from datetime import timedelta

from firstresponder import forms
from firstresponder.commands import handle_command, handle_submission, parse_command

from .fakes import NOW
from .test_service import declaration, make


def payload(text, channel="C0INCIDENT", user="U0ANALYST"):
    return {"text": text, "channel_id": channel, "user_id": user, "trigger_id": "T1"}


def sel(value):
    return {"value": {"selected_option": {"value": value} if value else None}}


def txt(value):
    return {"value": {"value": value}}


class CommandTest(unittest.TestCase):
    def setUp(self):
        self.svc, self.clock = make()
        self.replies = []
        self.inc = self.svc.declare(declaration(), "U0DECLARER")

    def run_cmd(self, text, **kw):
        handle_command(payload(text, **kw), client=self.svc.slack, respond=self.replies.append, service=self.svc,
                       config=self.svc.config, now=self.clock.now)

    def test_parse(self):
        self.assertEqual(parse_command(""), ("new", ""))
        self.assertEqual(parse_command("cybersecurity incident"), ("new", "cybersecurity incident"))
        self.assertEqual(parse_command("Declare phishing"), ("new", "phishing"))
        self.assertEqual(parse_command("lead <@U1|alex>"), ("lead", "<@U1|alex>"))

    def test_new_opens_declare_form_with_type(self):
        self.run_cmd("cybersecurity incident", channel="C0OTHER")
        view = self.svc.slack.called("views_open")[-1]["view"]
        self.assertEqual(view["callback_id"], forms.DECLARE)
        type_block = next(b for b in view["blocks"] if b["block_id"] == forms.B_TYPE)
        self.assertEqual(type_block["element"]["initial_option"]["value"], "security")

    def test_channel_commands_outside_incident_channel(self):
        self.run_cmd("update", channel="C0RANDOM")
        self.assertIn("only works inside an incident channel", self.replies[-1])

    def test_update_form_is_prefilled(self):
        self.run_cmd("update")
        view = self.svc.slack.called("views_open")[-1]["view"]
        self.assertEqual(view["private_metadata"], str(self.inc.id))
        current = next(b for b in view["blocks"] if b["block_id"] == forms.B_CURRENT)
        self.assertEqual(current["element"]["initial_value"], "- 12 received\n- 2 clicked")

    def test_lead_note_timeline(self):
        self.run_cmd("lead <@U0NEW|new>")
        self.assertEqual(self.svc.repo.get(self.inc.id).lead_id, "U0NEW")
        self.run_cmd("lead")
        self.assertEqual(self.svc.repo.get(self.inc.id).lead_id, "U0ANALYST")
        self.run_cmd("lead alex")
        self.assertIn("Mention the new lead", self.replies[-1])
        self.run_cmd("note")
        self.assertIn("Add the note text", self.replies[-1])
        self.run_cmd("note Blocked sender")
        self.run_cmd("timeline")
        self.assertIn("Blocked sender", self.replies[-1])

    def test_resolved_incident_refuses_changes(self):
        self.svc.resolve(self.inc.id, "", "U0D")
        self.run_cmd("update")
        self.assertIn("already resolved", self.replies[-1])
        self.run_cmd("timeline")
        self.assertIn("Resolved", self.replies[-1])

    def test_help(self):
        self.run_cmd("help")
        self.assertIn("/ir resolve", self.replies[-1])


class SubmissionTest(unittest.TestCase):
    def setUp(self):
        self.svc, self.clock = make()
        self.acks, self.notes = [], []

    def submit(self, callback_id, values, metadata=""):
        handle_submission(callback_id, {"state": {"values": values}, "private_metadata": metadata}, "U0ANALYST",
                          service=self.svc, config=self.svc.config, now=self.clock.now,
                          ack=lambda **kw: self.acks.append(kw), notify=self.notes.append)

    def declare_values(self, name="Phishing", update=NOW + timedelta(hours=1)):
        return {forms.B_NAME: txt(name), forms.B_SUMMARY: txt("s"), forms.B_TYPE: sel("security"),
                forms.B_SEVERITY: sel("sev2"), forms.B_CURRENT: txt("a"), forms.B_NEXT: txt("b"),
                forms.B_UPDATE: {"value": {"selected_date_time": int(update.timestamp())}}}

    def test_declare_errors_go_back_to_the_form(self):
        self.submit(forms.DECLARE, self.declare_values(name="", update=NOW - timedelta(minutes=5)))
        self.assertEqual(self.acks[0]["response_action"], "errors")
        self.assertEqual(set(self.acks[0]["errors"]), {forms.B_NAME, forms.B_UPDATE})
        self.assertEqual(self.svc.slack.called("conversations_create"), [])

    def test_declare_update_resolve_end_to_end(self):
        self.submit(forms.DECLARE, self.declare_values())
        self.assertEqual(self.acks[-1], {})
        inc = self.svc.repo.by_channel("C0INCIDENT")
        self.assertEqual((inc.name, inc.severity_slug), ("Phishing", "sev2"))

        upd = {forms.B_STATUS: sel("identified"), forms.B_SEVERITY: sel("sev1"), forms.B_CURRENT: txt("x"),
               forms.B_NEXT: txt("y"), forms.B_UPDATE: {"value": {"selected_date_time": int((NOW + timedelta(hours=2)).timestamp())}}}
        self.submit(forms.UPDATE, upd, metadata=str(inc.id))
        self.assertEqual(self.svc.repo.get(inc.id).status_slug, "identified")

        self.submit(forms.RESOLVE, {forms.B_RESOLUTION: txt("fixed")}, metadata=str(inc.id))
        self.assertIsNotNone(self.svc.repo.get(inc.id).resolved_at)

        self.submit(forms.RESOLVE, {forms.B_RESOLUTION: txt("again")}, metadata=str(inc.id))
        self.assertIn("already resolved", self.notes[-1])

    def test_unexpected_error_is_reported_not_raised(self):
        self.svc.slack.errors["conversations_create"] = [ValueError("boom")]
        self.svc.repo.create = None  # declare will fail before Slack
        self.submit(forms.DECLARE, self.declare_values())
        self.assertIn("Something went wrong", self.notes[-1])


if __name__ == "__main__":
    unittest.main()
