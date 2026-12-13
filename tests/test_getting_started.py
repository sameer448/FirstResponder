"""The dashboard's Getting started checklist, and choosing people per incident type."""

import unittest

from firstresponder.config import load_config

from . import test_web

MEMBERS = [{"id": "U01SAM2345", "name": "sam", "profile": {"real_name": "Sam Lee"}},
           {"id": "U01ANA6789", "name": "ana", "profile": {"real_name": "Ana Ruiz"}}]


class GettingStartedTest(unittest.TestCase):
    setUp_web = test_web.WebTest.setUp
    tearDown = test_web.WebTest.tearDown
    login = test_web.WebTest.login
    csrf = test_web.WebTest.csrf
    post = test_web.WebTest.post

    def setUp(self):
        self.setUp_web()
        self.svc.slack.users_list = lambda **kw: {"members": MEMBERS}

    def items(self):
        page = self.client.get("/").text
        return page

    def test_admins_see_the_checklist_until_they_dismiss_it(self):
        self.login("view")
        self.assertNotIn("Getting started", self.client.get("/").text)
        self.login()
        page = self.client.get("/").text
        for title in ("Getting started", "Run a practice incident", "Create an #incidents channel",
                      "Choose who responds to each kind of incident", "Connect paging", "Invite your teammates"):
            self.assertIn(title, page)
        self.assertIn("Sam Lee", page)                           # pick who leads the practice incident
        self.post("/getting-started/dismiss", {})
        self.assertNotIn("Getting started", self.client.get("/").text)

    def test_a_practice_incident_from_the_dashboard_links_you_to_slack(self):
        self.login()
        r = self.post("/getting-started/practice", {"lead": "U01SAM2345", "me": "on"})
        self.assertEqual(r.status_code, 303)
        drills = [i for i in self.svc.repo.list_incidents(limit=10) if i.is_drill]
        self.assertEqual((len(drills), drills[0].lead_id), (1, "U01SAM2345"))
        self.assertEqual(self.svc.repo.user_by_name("admin").slack_user_id, "U01SAM2345")
        welcome = [c for c in self.svc.slack.called("chat_postMessage") if c["channel"] == "U01SAM2345"
                   and "drill" in c.get("text", "")]
        self.assertTrue(welcome)
        page = self.client.get("/").text
        self.assertIn('class="done"', page)
        r = self.post("/getting-started/practice", {"lead": "U0NOTAMEMBER"})
        self.assertIn("Choose who leads", self.client.get(r.headers["location"]).text)

    def test_create_the_incidents_channel(self):
        self.login()
        self.post("/getting-started/announce", {})
        created = self.svc.slack.called("conversations_create")[-1]
        self.assertEqual((created["name"], created["is_private"]), ("incidents", False))
        self.assertTrue(load_config(str(self.config_path)).announce_channel)

    def test_the_security_template_only_while_nothing_is_customised(self):
        self.login()
        r = self.post("/getting-started/security-template", {})        # the fixture has a real incident
        self.assertIn("changed since setup", self.client.get(r.headers["location"]).text)
        self.svc.repo.update(self.inc.id, is_drill=True)                # only practice incidents now
        self.post("/getting-started/security-template", {})
        config = load_config(str(self.config_path))
        self.assertIn("ransomware", {t.slug for t in config.incident_types})
        self.assertTrue((self.config_path.parent / "workflows" / "materiality.yaml").exists())
        self.assertNotIn("Use the security team template", self.client.get("/").text)

    def test_choose_people_for_an_incident_type(self):
        self.login()
        slug = load_config(str(self.config_path)).incident_types[0].slug
        page = self.client.get(f"/settings/types/{slug}").text
        self.assertIn("Sam Lee (@sam)", page)
        form = {"name": "Security", "invite_people": ["U01SAM2345", "U01ANA6789"], "invite_users": "dpo@acme.test"}
        self.post(f"/settings/types/{slug}", form, page=f"/settings/types/{slug}")
        itype = load_config(str(self.config_path)).incident_type(slug)
        self.assertEqual(itype.invite_users, ("U01SAM2345", "U01ANA6789", "dpo@acme.test"))
        page = self.client.get("/").text
        self.assertIn("Choose who responds to each kind of incident", page)


if __name__ == "__main__":
    unittest.main()
