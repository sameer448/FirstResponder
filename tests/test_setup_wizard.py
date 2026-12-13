"""The browser setup page: setup code, connect Slack, create your login."""

import re
import tempfile
import unittest
from pathlib import Path

from fastapi.testclient import TestClient

from firstresponder.config import load_config
from firstresponder.db import Repository
from firstresponder.web import auth
from firstresponder.web.setup_wizard import MAX_CODE_TRIES, create_setup_app, setup_code

from .test_onboarding import GOOD_APP, GOOD_BOT, FakeClient

CSRF = re.compile(r'name="csrf" value="([^"]+)"')
PASSWORD = "correct horse battery"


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
                               client_factory=lambda token: FakeClient(token, sent=self.sent),
                               repo_factory=repo_factory, on_done=lambda: self.done.append(True), port=8790,
                               env={})
        return TestClient(app, follow_redirects=False)

    def unlock(self, client):
        r = client.post("/setup/code", data={"code": self.code.lower()})
        self.assertEqual((r.status_code, r.headers["location"]), (303, "/setup/slack"))
        return CSRF.search(client.get("/setup/slack").text).group(1)

    def connect(self, client):
        csrf = self.unlock(client)
        r = client.post("/setup/slack", data={"csrf": csrf, "bot_token": GOOD_BOT, "app_token": GOOD_APP})
        self.assertEqual(r.headers["location"], "/setup/account")
        return csrf

    def test_three_screens_and_you_are_in(self):
        client = self.app()
        self.assertEqual(client.get("/").headers["location"], "/setup")
        self.assertIn("Setup code", client.get("/setup").text)
        csrf = self.connect(client)
        page = client.get("/setup/account").text
        self.assertIn("Create your login", page)
        self.assertIn("Connected to <strong>Acme</strong>", page)
        for question in ("Who responds", "Choose a starter", "You in Slack", "Time zone"):
            self.assertNotIn(question, page)                  # no questions beyond the login

        r = client.post("/setup/account", data={"csrf": csrf, "username": "sam", "password": PASSWORD,
                                                "password2": "different password", "timezone": "Asia/Kolkata"})
        self.assertIn("not the same", r.text)
        done = client.post("/setup/account", data={"csrf": csrf, "username": "sam", "password": PASSWORD,
                                                   "password2": PASSWORD, "timezone": "Asia/Kolkata"})
        self.assertIn("You're all set", done.text)
        self.assertIn("Getting started", done.text)
        self.assertIn('http-equiv="refresh"', done.text)
        self.assertEqual(self.done, [True])

        config = load_config(str(self.config_path))
        self.assertEqual((config.identifier_prefix, config.timezone, config.api.port), ("INC", "Asia/Kolkata", 8790))
        self.assertTrue(all(not t.invite_users for t in config.incident_types))   # decided later, per type
        self.assertIn(f"SLACK_BOT_TOKEN={GOOD_BOT}", (self.dir / ".env").read_text(encoding="utf-8"))
        [user] = self.repos[-1].users()
        self.assertEqual((user.username, user.role), ("sam", "admin"))
        self.assertTrue(auth.check_password(PASSWORD, user.password_hash))
        self.assertEqual(self.sent, [])                       # nothing posted to Slack during setup
        self.assertIn("You're all set", client.get("/setup").text)

    def test_a_bad_time_zone_from_the_browser_falls_back_to_utc(self):
        client = self.app()
        csrf = self.connect(client)
        client.post("/setup/account", data={"csrf": csrf, "username": "sam", "password": PASSWORD,
                                            "password2": PASSWORD, "timezone": "Mars/Olympus"})
        self.assertEqual(load_config(str(self.config_path)).timezone, "UTC")

    def test_the_setup_code_guards_every_step(self):
        client = self.app()
        for path in ("/setup/slack", "/setup/account"):
            self.assertEqual(client.get(path).headers["location"], "/setup", path)
        r = client.post("/setup/slack", data={"bot_token": GOOD_BOT, "app_token": GOOD_APP})
        self.assertEqual(r.headers["location"], "/setup")
        for _ in range(MAX_CODE_TRIES):
            client.post("/setup/code", data={"code": "WRONG-CODE"})
        self.assertIn("Too many wrong codes", client.post("/setup/code", data={"code": self.code}).text)

    def test_the_login_screen_needs_slack_first(self):
        client = self.app()
        csrf = self.unlock(client)
        self.assertEqual(client.get("/setup/account").headers["location"], "/setup")
        r = client.post("/setup/account", data={"csrf": csrf, "username": "sam", "password": PASSWORD,
                                                "password2": PASSWORD})
        self.assertEqual(r.headers["location"], "/setup")
        self.assertFalse(self.config_path.exists())

    def test_csrf_is_required(self):
        client = self.app()
        self.unlock(client)
        r = client.post("/setup/slack", data={"csrf": "nope", "bot_token": GOOD_BOT, "app_token": GOOD_APP})
        self.assertEqual(r.headers["location"], "/setup")

    def test_bad_tokens_are_explained(self):
        client = self.app()
        csrf = self.unlock(client)
        r = client.post("/setup/slack", data={"csrf": csrf, "bot_token": "xoxb-bad", "app_token": GOOD_APP})
        self.assertIn("refused the bot token", r.text)

    def test_existing_settings_are_kept(self):
        self.config_path.write_text("identifier_prefix: OPS\n", encoding="utf-8")
        client = self.app()
        csrf = self.connect(client)
        client.post("/setup/account", data={"csrf": csrf, "username": "ops", "password": PASSWORD,
                                            "password2": PASSWORD})
        self.assertEqual(self.config_path.read_text(encoding="utf-8"), "identifier_prefix: OPS\n")

    def test_pages_carry_a_strict_content_security_policy(self):
        r = self.app().get("/setup")
        self.assertIn("script-src 'self'", r.headers["content-security-policy"])
        self.assertNotIn("unsafe-inline", r.headers["content-security-policy"])
        self.assertNotIn("<script>", r.text)


if __name__ == "__main__":
    unittest.main()
