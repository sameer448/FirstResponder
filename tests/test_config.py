import unittest
from datetime import date
from pathlib import Path

from firstresponder.config import ConfigError, load_config, parse_config
from firstresponder.messages import bullets, duration, escape
from firstresponder.naming import MAX_LEN, channel_name, numbered


class ConfigTest(unittest.TestCase):
    def test_defaults(self):
        c = parse_config({})
        self.assertEqual((c.slash_command, c.private_channels), ("/ir", True))
        self.assertEqual([t.slug for t in c.incident_types], ["security"])
        self.assertEqual(c.statuses[0].slug, "investigating")

    def test_example_config_loads(self):
        c = load_config(str(Path(__file__).resolve().parent.parent / "firstresponder.example.yaml"))
        self.assertEqual(c.incident_type("data-breach").channel_slug, "databreach")
        self.assertEqual(c.severity("sev1").name, "SEV1 - Critical")
        self.assertEqual(c.status("resolved").name, "Resolved")

    def test_rejects_bad_values(self):
        for bad in [
            {"slash_command": "/new incident"},
            {"channel": {"timezone": "Mars/Base"}},
            {"announce_channel": "#security"},
            {"default_bookmarks": [{"title": "x", "url": "javascript:alert(1)"}]},
            {"incident_types": {"security": {"invite_user": ["U1"]}}},
            {"incident_types": {"security": {"invite_users": ["@alex"]}}},
            {"incident_types": {}},
            {"default_incident_type": "nope"},
            {"statuses": ["Investigating", "Resolved"]},
            {"severities": ["High", "high"]},
            {"reminder_minutes_before": -1},
            {"surprise": 1},
        ]:
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                parse_config(bad)


class TextTest(unittest.TestCase):
    def test_channel_names(self):
        self.assertEqual(channel_name("ir", date(2026, 12, 2), "security", "Phishing: CEO's mailbox!"),
                         "ir-2026-12-02-security-phishing-ceo-s-mailbox")
        long = channel_name("ir", date(2026, 12, 2), "security", "a" * 200)
        self.assertEqual(len(long), MAX_LEN)
        self.assertTrue(numbered(long, 2).endswith("-2") and len(numbered(long, 2)) == MAX_LEN)

    def test_bullets_escape_duration(self):
        self.assertEqual(bullets("- a\n* b\n1. c\n\n-5% d"), ["a", "b", "c", "-5% d"])
        self.assertEqual(escape("<!here> & <x|y>"), "&lt;!here&gt; &amp; &lt;x|y&gt;")
        from datetime import timedelta

        self.assertEqual(duration(timedelta(minutes=5)), "5m")
        self.assertEqual(duration(timedelta(hours=26, minutes=3)), "1d 2h 3m")


if __name__ == "__main__":
    unittest.main()
