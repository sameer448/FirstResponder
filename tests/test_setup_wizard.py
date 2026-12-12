"""The browser setup wizard, end to end with a fake Slack."""

import re
import tempfile
import unittest
import unittest.mock
from pathlib import Path

from fastapi.testclient import TestClient

from firstresponder.config import load_config
from firstresponder.db import Repository
from firstresponder.web import auth
from firstresponder.web.setup_wizard import MAX_CODE_TRIES, create_setup_app, setup_code

from .fakes import NOW
from .test_onboarding import GOOD_APP, GOOD_BOT, FakeClient

CSRF = re.compile(r'name="csrf" value="([^"]+)"')
MEMBERS = [
    {"id": "U01SAM2345", "name": "sam", "real_name": "Sam Lee", "profile": {"real_name": "Sam Lee"}},
    {"id": "U01ANA6789", "name": "ana", "profile": {"real_name": "Ana Ruiz"}},
    {"id": "U0BOT1", "name": "somebot", "is_bot": True, "profile": {"real_name": "Some Bot"}},
    {"id": "U0GONE", "name": "gone", "deleted": True, "profile": {"real_name": "Gone"}},
]


class WizardClient(FakeClient):
    def users_list(self, limit=200, cursor=None):
        return {"members": MEMBERS, "response_metadata": {"next_cursor": ""}}


class WizardTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.config_path = self.dir / "firstresponder.yaml"
        self.sent, self.done, self.repos = [], [], []
        self.code = setup_code()

    def tearDown(self):
        for repo in self.repos:
            repo.engine.dispose()
        self.tmp.cleanup()

    def app(self):
        def repo_factory(url):
            repo = Repository(f"sqlite:///{self.dir / 'fr.db'}")
            self.repos.append(repo)
            return repo

        app = create_setup_app(self.config_path, code=self.code,
                               client_factory=lambda token: WizardClient(token, sent=self.sent),
                               repo_factory=repo_factory, on_done=lambda: self.done.append(True), port=8790,
                               env={})
        return TestClient(app, follow_redirects=False)

    def unlock(self, client):
        r = client.post("/setup/code", data={"code": self.code.lower()})
        self.assertEqual((r.status_code, r.headers["location"]), (303, "/setup/slack"))
        page = client.get("/setup/slack").text
        return CSRF.search(page).group(1)

    def walk(self, client, *, pack="security"):
        csrf = self.unlock(client)
        r = client.post("/setup/slack", data={"csrf": csrf, "bot_token": GOOD_BOT, "app_token": GOOD_APP})
        self.assertEqual(r.headers["location"], "/setup/starter")
        self.assertEqual(client.post("/setup/starter", data={"csrf": csrf, "pack": pack}).headers["location"],
                         "/setup/people")
        return csrf

    def test_the_whole_wizard(self):
        client = self.app()
        self.assertEqual(client.get("/").headers["location"], "/setup")
        self.assertIn("Setup code", client.get("/setup").text)
        csrf = self.walk(client)

        page = client.get("/setup/people").text
        for name in ("Phishing", "Ransomware", "Data breach", "Sam Lee", "Ana Ruiz", 'class="matrix"'):
            self.assertIn(name, page)                           # a small workspace gets one grid of checkboxes
        self.assertNotIn("Some Bot", page)                      # no bots or deactivated people
        self.assertNotIn("Gone", page)
        r = client.post("/setup/people", data={"csrf": csrf, "invite_phishing": ["U01SAM2345", "U01ANA6789"],
                                               "invite_ransomware": "U01SAM2345", "emails_data-breach": "dpo@acme.test",
                                               "timezone": "Asia/Kolkata"})
        self.assertEqual(r.headers["location"], "/setup/account")

        r = client.post("/setup/account", data={"csrf": csrf, "username": "sam", "password": "short",
                                                "password2": "short", "me": "U01SAM2345"})
        self.assertIn("12 characters", r.text)
        r = client.post("/setup/account", data={"csrf": csrf, "username": "sam", "password": "correct horse battery",
                                                "password2": "correct horse battery", "me": "U01SAM2345"})
        self.assertEqual(r.headers["location"], "/setup/review")
        review = client.get("/setup/review").text
        self.assertIn("Sam Lee, Ana Ruiz", review)
        self.assertIn("dpo@acme.test", review)
        self.assertIn("Asia/Kolkata", review)

        done = client.post("/setup/review", data={"csrf": csrf})
        self.assertIn("FirstResponder is set up", done.text)
        self.assertIn('http-equiv="refresh"', done.text)
        self.assertEqual(self.done, [True])

        config = load_config(str(self.config_path))
        invited = {t.slug: t.invite_users for t in config.incident_types}
        self.assertEqual(invited["phishing"], ("U01SAM2345", "U01ANA6789"))
        self.assertEqual(invited["ransomware"], ("U01SAM2345",))
        self.assertEqual(invited["data-breach"], ("dpo@acme.test",))
        self.assertEqual(invited["security"], ())
        self.assertEqual((config.timezone, config.api.port), ("Asia/Kolkata", 8790))
        env = (self.dir / ".env").read_text(encoding="utf-8")
        self.assertIn(f"SLACK_BOT_TOKEN={GOOD_BOT}", env)
        [user] = self.repos[-1].users()
        self.assertEqual((user.username, user.role, user.slack_user_id), ("sam", "admin", "U01SAM2345"))
        self.assertTrue(auth.check_password("correct horse battery", user.password_hash))
        [welcome] = self.sent
        self.assertEqual(welcome["channel"], "U01SAM2345")
        self.assertIn("/ir drill", welcome["text"])
        self.assertIn("FirstResponder is set up", client.get("/setup").text)   # finished: nothing more to do

    def test_a_large_workspace_gets_searchable_lists(self):
        many = [{"id": f"U01MANY{n:04d}", "name": f"user{n}", "profile": {"real_name": f"Person {n}"}}
                for n in range(30)]
        client = self.app()
        with unittest.mock.patch.object(WizardClient, "users_list",
                                        lambda self, limit=200, cursor=None: {"members": many}):
            csrf = self.walk(client, pack="general")
        page = client.get("/setup/people").text
        self.assertNotIn('class="matrix"', page)
        self.assertIn('data-filter-for="invite_outage"', page)
        self.assertIn("Person 7 (@user7)", page)
        r = client.post("/setup/people", data={"csrf": csrf, "invite_outage": ["U01MANY0003", "U01MANY0004"],
                                               "timezone": "UTC"})
        self.assertEqual(r.headers["location"], "/setup/account")
        page = client.get("/setup/people").text                  # going back shows what was chosen
        self.assertIn('value="U01MANY0003" selected', page)
        self.assertNotIn('value="U01MANY0005" selected', page)

    def test_the_setup_code_guards_every_step(self):
        client = self.app()
        for path in ("/setup/slack", "/setup/starter", "/setup/people", "/setup/account", "/setup/review"):
            self.assertEqual(client.get(path).headers["location"], "/setup", path)
        r = client.post("/setup/slack", data={"bot_token": GOOD_BOT, "app_token": GOOD_APP})
        self.assertEqual(r.headers["location"], "/setup")
        for _ in range(MAX_CODE_TRIES):
            client.post("/setup/code", data={"code": "WRONG-CODE"})
        self.assertIn("Too many wrong codes", client.post("/setup/code", data={"code": self.code}).text)

    def test_csrf_is_required(self):
        client = self.app()
        self.unlock(client)
        r = client.post("/setup/slack", data={"csrf": "nope", "bot_token": GOOD_BOT, "app_token": GOOD_APP})
        self.assertEqual(r.headers["location"], "/setup")

    def test_bad_tokens_and_bad_emails_are_explained(self):
        client = self.app()
        csrf = self.unlock(client)
        r = client.post("/setup/slack", data={"csrf": csrf, "bot_token": "xoxb-bad", "app_token": GOOD_APP})
        self.assertIn("refused the bot token", r.text)
        client.post("/setup/slack", data={"csrf": csrf, "bot_token": GOOD_BOT, "app_token": GOOD_APP})
        client.post("/setup/starter", data={"csrf": csrf, "pack": "general"})
        r = client.post("/setup/people", data={"csrf": csrf, "emails_outage": "not-an-email", "timezone": "UTC"})
        self.assertIn("Not an email address", r.text)

    def test_existing_settings_are_kept(self):
        self.config_path.write_text("identifier_prefix: OPS\n", encoding="utf-8")
        client = self.app()
        csrf = self.unlock(client)
        r = client.post("/setup/slack", data={"csrf": csrf, "bot_token": GOOD_BOT, "app_token": GOOD_APP})
        self.assertEqual(r.headers["location"], "/setup/account")              # no starter, no people
        client.post("/setup/account", data={"csrf": csrf, "username": "ops", "password": "correct horse battery",
                                            "password2": "correct horse battery"})
        self.assertIn("existing settings file is kept", client.get("/setup/review").text)
        client.post("/setup/review", data={"csrf": csrf})
        self.assertEqual(self.config_path.read_text(encoding="utf-8"), "identifier_prefix: OPS\n")

    def test_pages_carry_a_strict_content_security_policy(self):
        r = self.app().get("/setup")
        self.assertIn("script-src 'self'", r.headers["content-security-policy"])
        self.assertNotIn("unsafe-inline", r.headers["content-security-policy"])
        self.assertNotIn("<script>", r.text)


if __name__ == "__main__":
    unittest.main()
