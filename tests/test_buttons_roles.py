import unittest
from datetime import timedelta

from firstresponder import forms, messages
from firstresponder.commands import handle_button, handle_command, handle_submission
from firstresponder.config import ConfigError, parse_config
from firstresponder.forms import Update
from firstresponder.service import IncidentError

from .fakes import NOW
from .test_service import declaration, make


def actions_block(blocks):
    return next((b for b in blocks if b.get("type") == "actions"), None)


class PinnedMessageTest(unittest.TestCase):
    def setUp(self):
        self.svc, self.clock = make()
        self.inc = self.svc.declare(declaration(), "U0DECLARER")
        self.s = self.svc.slack

    def test_kickoff_has_buttons_and_role_fields(self):
        kickoff = self.s.posts_to("C0INCIDENT")[0]["blocks"]
        buttons = actions_block(kickoff)["elements"]
        self.assertEqual([b["action_id"] for b in buttons],
                         [messages.BTN_UPDATE, messages.BTN_ROLES, messages.BTN_TASKS, messages.BTN_NOTE,
                          messages.BTN_LINK, messages.BTN_RESOLVE, messages.BTN_MORE])
        self.assertTrue(all(b["value"] == str(self.inc.id) for b in buttons if b["type"] == "button"))
        self.assertEqual(buttons[-1]["options"][0]["value"], f"timeline:{self.inc.id}")
        self.assertEqual(buttons[4]["url"], "https://zoom.us/j/1?pwd=x")
        fields = str([b for b in kickoff if b.get("fields")][0]["fields"])
        for role in ("Incident Lead", "Communications Lead", "Technical Lead", "Scribe"):
            self.assertIn(role, fields)

    def test_pinned_message_follows_updates(self):
        self.svc.post_update(self.inc.id, Update("contained", "sev2", "- Blocked sender", "", NOW + timedelta(hours=2)),
                             "U0ANALYST")
        edit = self.s.called("chat_update")[-1]
        self.assertEqual((edit["channel"], edit["ts"]), ("C0INCIDENT", self.svc.repo.get(self.inc.id).kickoff_ts))
        body = str(edit["blocks"])
        self.assertIn("Contained", body)
        self.assertIn("SEV2 - High", body)
        self.assertIn("Blocked sender", body)

    def test_resolved_message_loses_buttons(self):
        self.clock.now = NOW + timedelta(minutes=45)
        self.svc.resolve(self.inc.id, "done", "U0D")
        edit = self.s.called("chat_update")[-1]["blocks"]
        self.assertIsNone(actions_block(edit))
        self.assertIn("*Resolved* after 45m", str(edit))


class RolesTest(unittest.TestCase):
    def setUp(self):
        self.svc, self.clock = make()
        self.inc = self.svc.declare(declaration(), "U0DECLARER")
        self.s = self.svc.slack

    def test_assign_invites_posts_and_records(self):
        self.svc.assign_roles(self.inc.id, {"lead": "U0LEAD", "comms": "U0COMMS", "tech": None, "scribe": None},
                              "U0DECLARER")
        self.assertEqual(self.s.called("conversations_invite")[-1]["users"], "U0LEAD,U0COMMS")
        self.assertEqual(self.svc.repo.get(self.inc.id).lead_id, "U0LEAD")
        self.assertEqual(self.svc.roles(self.inc.id), {"comms": "U0COMMS"})
        post = self.s.posts_to("C0INCIDENT")[-1]["text"]
        self.assertIn("Incident Lead: <@U0DECLARER> → <@U0LEAD>", post)
        self.assertIn("Communications Lead: _unassigned_ → <@U0COMMS>", post)
        self.assertIn("<@U0COMMS>", str(self.s.called("chat_update")[-1]["blocks"]))
        self.assertIn("Communications Lead", self.svc.timeline(self.inc.id))

        self.svc.assign_roles(self.inc.id, {"lead": "U0LEAD", "comms": None}, "U0LEAD")
        self.assertEqual(self.svc.roles(self.inc.id), {})

    def test_refusals(self):
        with self.assertRaises(IncidentError):
            self.svc.assign_roles(self.inc.id, {"lead": "U0DECLARER"}, "U0D")  # nothing changed
        with self.assertRaises(IncidentError):
            self.svc.assign_roles(self.inc.id, {"lead": "U0DECLARER", "scribe": "U0BOT"}, "U0D")
        self.svc.resolve(self.inc.id, "", "U0D")
        with self.assertRaises(IncidentError):
            self.svc.assign_roles(self.inc.id, {"lead": "U0X"}, "U0D")

    def test_invite_problem_is_reported_but_role_saved(self):
        self.s.invite_errors = [{"user": "U0EXT", "error": "user_is_restricted"}]
        self.svc.assign_roles(self.inc.id, {"lead": "U0DECLARER", "tech": "U0EXT"}, "U0D")
        self.assertEqual(self.svc.roles(self.inc.id), {"tech": "U0EXT"})
        self.assertIn("user_is_restricted", self.s.posts_to("C0INCIDENT")[-1]["text"])

    def test_roles_form_round_trip(self):
        self.svc.repo.set_role(self.inc.id, "scribe", "U0SCRIBE")
        view = forms.build_roles(self.svc.config, self.svc.repo.get(self.inc.id), self.svc.roles(self.inc.id))
        initial = {b["block_id"]: b["element"].get("initial_user") for b in view["blocks"] if b["type"] == "input"}
        self.assertEqual(initial, {"role_lead": "U0DECLARER", "role_comms": None, "role_tech": None,
                                   "role_scribe": "U0SCRIBE"})
        values = {"role_lead": {"value": {"selected_user": "U0L"}}, "role_comms": {"value": {"selected_user": "U0C"}},
                  "role_tech": {"value": {"selected_user": None}}, "role_scribe": {"value": {"selected_user": "U0SCRIBE"}}}
        acks = []
        handle_submission(forms.ROLES, {"state": {"values": values}, "private_metadata": str(self.inc.id)}, "U0D",
                          service=self.svc, config=self.svc.config, now=NOW, ack=lambda **kw: acks.append(kw),
                          notify=lambda t: None)
        self.assertEqual(acks, [{}])
        self.assertEqual(self.svc.roles(self.inc.id), {"comms": "U0C", "scribe": "U0SCRIBE"})
        self.assertEqual(forms.parse_roles({"role_lead": {"value": {}}}, self.svc.config)[1],
                         {"role_lead": "Every incident needs a lead."})

    def test_roles_command_opens_form(self):
        handle_command({"text": "roles", "channel_id": "C0INCIDENT", "user_id": "U0D", "trigger_id": "T"},
                       client=self.s, respond=lambda t: None, service=self.svc, config=self.svc.config, now=NOW)
        self.assertEqual(self.s.called("views_open")[-1]["view"]["callback_id"], forms.ROLES)

    def test_roles_config(self):
        self.assertEqual(parse_config({"roles": []}).roles, ())
        self.assertEqual([r.slug for r in parse_config({"roles": ["Customer Liaison"]}).roles], ["customer-liaison"])
        for bad in ({"roles": [{"slug": "lead", "name": "Lead"}]}, {"roles": [f"R{i}" for i in range(7)]}):
            with self.assertRaises(ConfigError):
                parse_config(bad)


class ButtonTest(unittest.TestCase):
    def setUp(self):
        self.svc, self.clock = make()
        self.inc = self.svc.declare(declaration(), "U0DECLARER")
        self.s = self.svc.slack

    def click(self, action_id, value=None, channel="C0INCIDENT"):
        handle_button(action_id, str(self.inc.id) if value is None else value, user_id="U0ANALYST",
                      channel_id=channel, trigger_id="T9", client=self.s, service=self.svc,
                      config=self.svc.config, now=self.clock.now)

    def test_each_button_opens_its_form(self):
        expected = {messages.BTN_UPDATE: forms.UPDATE, messages.BTN_ROLES: forms.ROLES,
                    messages.BTN_NOTE: forms.NOTE, messages.BTN_RESOLVE: forms.RESOLVE}
        for action_id, callback in expected.items():
            self.click(action_id)
            opened = self.s.called("views_open")[-1]
            self.assertEqual((opened["trigger_id"], opened["view"]["callback_id"]), ("T9", callback))

    def test_timeline_is_ephemeral(self):
        self.click(messages.BTN_TIMELINE)
        reply = self.s.called("chat_postEphemeral")[-1]
        self.assertEqual(reply["user"], "U0ANALYST")
        self.assertIn("Declared IR-1", reply["text"])

    def test_buttons_from_elsewhere_or_after_resolve_are_refused(self):
        self.click(messages.BTN_UPDATE, channel="C0OTHER")
        self.click(messages.BTN_UPDATE, value="abc")
        self.assertEqual(self.s.called("views_open"), [])
        self.svc.resolve(self.inc.id, "", "U0D")
        self.click(messages.BTN_RESOLVE)
        self.assertIn("already resolved", self.s.called("chat_postEphemeral")[-1]["text"])
        self.click(messages.BTN_NOTE)  # notes are still allowed after resolve
        self.assertEqual(self.s.called("views_open")[-1]["view"]["callback_id"], forms.NOTE)

    def test_note_form_adds_to_timeline(self):
        acks = []
        values = {forms.B_NOTE: {"value": {"value": "Found the phishing kit"}}}
        handle_submission(forms.NOTE, {"state": {"values": values}, "private_metadata": str(self.inc.id)}, "U0A",
                          service=self.svc, config=self.svc.config, now=NOW, ack=lambda **kw: acks.append(kw),
                          notify=lambda t: None)
        self.assertIn("Found the phishing kit", self.svc.timeline(self.inc.id))
        handle_submission(forms.NOTE, {"state": {"values": {}}, "private_metadata": str(self.inc.id)}, "U0A",
                          service=self.svc, config=self.svc.config, now=NOW, ack=lambda **kw: acks.append(kw),
                          notify=lambda t: None)
        self.assertEqual(acks[-1]["response_action"], "errors")


if __name__ == "__main__":
    unittest.main()
