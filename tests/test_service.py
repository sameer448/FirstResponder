import unittest
from datetime import timedelta

from firstresponder.config import parse_config
from firstresponder.db import Repository
from firstresponder.forms import Declaration, Update
from firstresponder.service import IncidentError, IncidentService

from .fakes import NOW, FakeSlack, FakeZoom, SlackErr

CONFIG = {
    "channel": {"timezone": "America/Chicago"},
    "announce_channel": "C0ANNOUNCE",
    "reminder_minutes_before": 10,
    "zoom": {"enabled": True},
    "default_bookmarks": [{"title": "Incident Response Plan", "url": "https://example.com/irp"}],
    "incident_types": {
        "security": {
            "invite_users": ["U0ANALYST", "lead@example.com", "nobody@example.com"],
            "invite_groups": ["secops-oncall"],
            "bookmarks": [{"title": "Security playbook", "url": "https://example.com/pb"}],
        },
        "infrastructure": {"zoom": False},
    },
}


def declaration(**kw):
    base = dict(name="Phishing of finance team", summary="Emails <reached> 12 users", type_slug="security",
                severity_slug="sev1", current_status="- 12 received\n- 2 clicked", next_steps="Reset passwords",
                next_update=NOW + timedelta(hours=1))
    base.update(kw)
    return Declaration(**base)


class Clock:
    def __init__(self):
        self.now = NOW

    def __call__(self):
        return self.now


def make(config=None, slack=None, zoom=None):
    clock = Clock()
    svc = IncidentService(config=parse_config(config or CONFIG), repo=Repository(), slack=slack or FakeSlack(),
                          bot_user_id="U0BOT", zoom=zoom if zoom is not None else FakeZoom(), clock=clock)
    return svc, clock


class DeclareTest(unittest.TestCase):
    def test_full_declare(self):
        svc, _ = make()
        inc = svc.declare(declaration(), "U0DECLARER")
        s = svc.slack

        self.assertEqual(svc.identifier(inc), "IR-1")
        create = s.called("conversations_create")[0]
        self.assertEqual(create, {"name": "ir-2026-12-02-security-phishing-of-finance-team", "is_private": True})
        invite = s.called("conversations_invite")[0]
        # declarer first, emails resolved, groups expanded, bot and duplicates removed
        self.assertEqual(invite["users"], "U0DECLARER,U0ANALYST,U0LEADMAIL,U0SEC1,U0SEC2")
        self.assertTrue(invite["force"])
        self.assertEqual([b["title"] for b in s.called("bookmarks_add")],
                         ["Incident Response Plan", "Security playbook", "Zoom bridge"])
        self.assertEqual(svc.zoom.topics, ["Incident bridge IR-1"])

        kickoff = s.posts_to("C0INCIDENT")[0]
        body = str(kickoff["blocks"])
        self.assertIn("&lt;reached&gt;", body)
        self.assertIn("• 2 clicked", body)
        self.assertIn("<@U0DECLARER>", body)  # lead defaults to the declarer

        reminder = s.called("chat_scheduleMessage")[0]
        self.assertEqual(reminder["post_at"], int((NOW + timedelta(minutes=50)).timestamp()))

        announce = s.posts_to("C0ANNOUNCE")[0]["text"]
        self.assertIn("IR-1", announce)
        self.assertNotIn("Phishing", announce)  # no incident name in the wide channel

        notes = [p["text"] for p in s.posts_to("C0INCIDENT") if "Setup notes" in p.get("text", "")]
        self.assertEqual(len(notes), 1)
        self.assertIn("nobody@example.com", notes[0])
        self.assertIn("<#C0INCIDENT>", s.posts_to("U0DECLARER")[0]["text"])

        stored = svc.repo.by_channel("C0INCIDENT")
        self.assertEqual((stored.id, stored.lead_id, stored.status_slug), (inc.id, "U0DECLARER", "investigating"))
        self.assertEqual(stored.reminder_id, "Q2")
        self.assertEqual(s.called("pins_add")[0]["timestamp"], stored.kickoff_ts)

    def test_name_taken_gets_number(self):
        svc, _ = make(slack=FakeSlack(errors={"conversations_create": [SlackErr("name_taken")]}))
        svc.declare(declaration(), "U0D")
        self.assertTrue(svc.slack.called("conversations_create")[1]["name"].endswith("-finance-team-2"))

    def test_channel_failure_is_recorded_and_reported(self):
        svc, _ = make(slack=FakeSlack(errors={"conversations_create": [SlackErr("restricted_action")]}))
        inc = svc.declare(declaration(), "U0D")
        self.assertIsNone(svc.repo.get(inc.id).channel_id)
        self.assertIn("restricted_action", svc.slack.posts_to("U0D")[0]["text"])
        self.assertEqual(svc.slack.called("conversations_invite"), [])
        self.assertIn("restricted_action", svc.timeline(inc.id))

    def test_failures_after_channel_creation_do_not_stop_setup(self):
        slack = FakeSlack(errors={"bookmarks_add": [SlackErr("not_allowed")]},
                          invite_errors=[{"user": "U0SEC2", "error": "user_is_restricted"}])
        svc, _ = make(slack=slack, zoom=FakeZoom(error=RuntimeError("zoom down")))
        svc.declare(declaration(), "U0D")
        notes = [p["text"] for p in slack.posts_to("C0INCIDENT") if "Setup notes" in p.get("text", "")][0]
        for expected in ("zoom down", "not_allowed", "U0SEC2"):
            self.assertIn(expected, notes)
        self.assertTrue(slack.called("pins_add"))
        self.assertTrue(slack.called("chat_scheduleMessage"))

    def test_type_without_zoom_and_public_option(self):
        svc, _ = make({**CONFIG, "channel": {"private": False}})
        svc.declare(declaration(type_slug="infrastructure"), "U0D")
        self.assertEqual(svc.zoom.topics, [])
        self.assertFalse(svc.slack.called("conversations_create")[0]["is_private"])

    def test_unknown_type_is_refused(self):
        svc, _ = make()
        with self.assertRaises(IncidentError):
            svc.declare(declaration(type_slug="nope"), "U0D")


class LifecycleTest(unittest.TestCase):
    def setUp(self):
        self.svc, self.clock = make()
        self.inc = self.svc.declare(declaration(), "U0DECLARER")

    def test_update_posts_changes_and_moves_reminder(self):
        self.clock.now = NOW + timedelta(minutes=30)
        upd = Update("contained", "sev2", "- Sender blocked", "- Reset passwords\n- Review logs", NOW + timedelta(hours=3))
        inc = self.svc.post_update(self.inc.id, upd, "U0ANALYST")
        s = self.svc.slack
        post = str(s.posts_to("C0INCIDENT")[-1]["blocks"])
        self.assertIn("Update #1", post)
        self.assertIn("*Status:* ~Investigating~ → *Contained*", post)
        self.assertIn("*Severity:* ~SEV1 - Critical~ → *SEV2 - High*", post)
        topic = s.called("conversations_setTopic")[-1]["topic"]
        self.assertEqual(topic, ":large_orange_circle: SEV2 - High · :shield: Contained · IR-1")
        self.assertIn("• Review logs", post)
        self.assertEqual(s.called("chat_deleteScheduledMessage")[0]["scheduled_message_id"], "Q2")
        self.assertEqual(len(s.called("chat_scheduleMessage")), 2)
        self.assertNotIn(inc.reminder_id, (None, "Q2"))
        self.assertEqual(s.called("chat_scheduleMessage")[-1]["post_at"],
                         int((NOW + timedelta(hours=3) - timedelta(minutes=10)).timestamp()))
        self.assertEqual((inc.status_slug, inc.severity_slug, inc.update_count), ("contained", "sev2", 1))
        self.assertIn("Update #1", self.svc.timeline(inc.id))

    def test_lead_handover_invites_and_announces(self):
        self.svc.set_lead(self.inc.id, "U0NEWLEAD", "U0DECLARER")
        s = self.svc.slack
        self.assertEqual(s.called("conversations_invite")[-1]["users"], "U0NEWLEAD")
        self.assertIn("<@U0NEWLEAD> is now the incident lead", s.posts_to("C0INCIDENT")[-1]["text"])
        with self.assertRaises(IncidentError):
            self.svc.set_lead(self.inc.id, "U0NEWLEAD", "U0DECLARER")
        with self.assertRaises(IncidentError):
            self.svc.set_lead(self.inc.id, "U0BOT", "U0DECLARER")

    def test_lead_already_in_channel_is_fine(self):
        self.svc.slack.errors["conversations_invite"] = [SlackErr("already_in_channel")]
        self.assertEqual(self.svc.set_lead(self.inc.id, "U0SEC1", "U0SEC1").lead_id, "U0SEC1")

    def test_resolve(self):
        self.clock.now = NOW + timedelta(hours=2, minutes=15)
        inc = self.svc.resolve(self.inc.id, "Passwords reset, domain blocked", "U0DECLARER")
        s = self.svc.slack
        self.assertEqual(inc.status_slug, "resolved")
        self.assertIsNone(inc.reminder_id)
        self.assertEqual(len(s.called("chat_deleteScheduledMessage")), 1)
        self.assertIn("2h 15m", str(s.posts_to("C0INCIDENT")[-1]["blocks"]))
        self.assertIn("2h 15m", s.posts_to("C0ANNOUNCE")[-1]["text"])
        for action in (lambda: self.svc.resolve(inc.id, "", "U0D"),
                       lambda: self.svc.post_update(inc.id, Update("contained", "sev1", "", "", NOW + timedelta(hours=5)), "U0D"),
                       lambda: self.svc.set_lead(inc.id, "U0X", "U0D")):
            with self.assertRaises(IncidentError):
                action()

    def test_notes_land_on_timeline_escaped(self):
        self.svc.add_note(self.inc.id, "Blocked <!channel> sender", "U0ANALYST")
        text = self.svc.timeline(self.inc.id)
        self.assertIn("Blocked &lt;!channel&gt; sender", text)
        self.assertIn("<@U0ANALYST>", text)

    def test_reminder_too_soon_is_noted(self):
        self.clock.now = NOW + timedelta(minutes=10)
        self.svc.post_update(self.inc.id, Update("contained", "sev1", "", "", NOW + timedelta(minutes=15)), "U0D")
        self.assertIn("too soon", self.svc.slack.posts_to("C0INCIDENT")[-1]["text"])


if __name__ == "__main__":
    unittest.main()
