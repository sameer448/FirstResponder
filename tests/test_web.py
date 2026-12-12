"""Phase 4: the web UI, its sign-in, and settings that apply while running."""

import re
import tempfile
import textwrap
import unittest
from pathlib import Path

from fastapi import FastAPI
from fastapi.testclient import TestClient

from firstresponder.api import create_api
from firstresponder.config import load_config
from firstresponder.db import Repository
from firstresponder.runtime import Runtime
from firstresponder.service import IncidentService
from firstresponder.settings_store import SettingsStore
from firstresponder.web import auth, mount_web
from firstresponder.workflows import WorkflowEngine, load_workflows

from .fakes import NOW, FakeSlack, FakeZoom
from .test_service import Clock, declaration

CONFIG_YAML = textwrap.dedent("""\
    # Our incident settings. This comment must survive edits from the web UI.
    identifier_prefix: IR   # keep short
    channel:
      timezone: America/Chicago
    severities:
      - {slug: sev1, name: SEV1 - Critical}
      - {slug: sev2, name: SEV2 - High}
    incident_types:
      security:
        name: Security
        bookmarks:
          - {title: Playbook, url: "https://example.com/pb"}   # the main playbook
      phishing:
        name: Phishing
    custom_fields:
      - slug: attack_vector
        name: Attack vector
        type: select
        options: [Phishing, Malware]
    web:
      enabled: true
    workflows_dir: workflows
""")

WORKFLOW = textwrap.dedent("""\
    id: tag-vector
    name: Tag the vector
    triggers: [manual]
    steps:
      - action: incident.set_field
        field: attack_vector
        value: Phishing
""")
CSRF = re.compile(r'name="csrf" value="([^"]+)"')
PASSWORD = "correct horse battery"


class WebTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.config_path = root / "firstresponder.yaml"
        self.config_path.write_text(CONFIG_YAML, encoding="utf-8")
        (root / "workflows").mkdir()
        (root / "workflows" / "tag.yaml").write_text(WORKFLOW, encoding="utf-8")
        config = load_config(str(self.config_path))
        self.clock = Clock()
        self.svc = IncidentService(config=config, repo=Repository(), slack=FakeSlack(), bot_user_id="U0BOT",
                                   zoom=FakeZoom(), clock=self.clock)
        self.engine = WorkflowEngine(workflows=load_workflows(root / "workflows", config), service=self.svc,
                                     session=object(), submit=lambda fn, *a: fn(*a), clock=self.clock)
        self.runtime = Runtime(config_path=self.config_path, service=self.svc, engine=self.engine, env={})
        self.store = SettingsStore(self.runtime, clock=self.clock)
        app = FastAPI()
        create_api(service=self.svc, clock=self.clock, engine=self.engine, app=app)
        self.throttle = auth.LoginThrottle()
        mount_web(app, runtime=self.runtime, store=self.store, clock=self.clock, throttle=self.throttle)
        self.client = TestClient(app, follow_redirects=False)
        for name, role in (("admin", "admin"), ("resp", "responder"), ("view", "viewer")):
            auth.create_user(self.svc.repo, name, PASSWORD, role, now=NOW)
        self.inc = self.svc.declare(declaration(), "U0LEAD")

    def tearDown(self):
        self.tmp.cleanup()

    def login(self, name="admin", password=PASSWORD):
        self.client.cookies.clear()
        return self.client.post("/login", data={"username": name, "password": password, "next": "/"})

    def csrf(self, path="/"):
        return CSRF.search(self.client.get(path).text).group(1)

    def post(self, path, data, page="/"):
        return self.client.post(path, data={**data, "csrf": self.csrf(page)})

    def follow(self, response):
        self.assertEqual(response.status_code, 303, response.text[:500])
        return self.client.get(response.headers["location"])

    # ---- sign-in ---------------------------------------------------------------------------

    def test_pages_need_sign_in(self):
        r = self.client.get("/incidents/1")
        self.assertEqual(r.status_code, 303)
        self.assertEqual(r.headers["location"], "/login?next=%2Fincidents%2F1")
        self.assertEqual(self.client.get("/login").status_code, 200)
        self.assertEqual(self.client.get("/healthz").status_code, 200)

    def test_sign_in_sets_a_safe_cookie_and_headers(self):
        r = self.login()
        self.assertEqual(r.status_code, 303)
        cookie = r.headers["set-cookie"]
        self.assertIn("HttpOnly", cookie)
        self.assertIn("SameSite=lax", cookie)
        page = self.client.get("/")
        self.assertEqual(page.status_code, 200)
        self.assertIn("Active incidents", page.text)
        self.assertIn("Phishing of finance team", page.text)
        self.assertIn("script-src 'self'", page.headers["content-security-policy"])
        self.assertEqual(page.headers["x-frame-options"], "DENY")
        self.assertIsNotNone(self.svc.repo.user_by_name("admin").last_login_at)

    def test_wrong_password_and_lockout(self):
        self.assertEqual(self.login(password="wrong password!").status_code, 401)
        for _ in range(4):
            self.login(password="wrong password!")
        r = self.login()  # right password, but locked out now
        self.assertEqual(r.status_code, 401)
        self.assertIn("Too many failed attempts", r.text)
        self.assertEqual(self.login("resp").status_code, 303)  # other accounts are unaffected

    def test_open_redirect_is_refused(self):
        r = self.client.post("/login", data={"username": "admin", "password": PASSWORD, "next": "//evil.example"})
        self.assertEqual(r.headers["location"], "/")

    def test_disabled_user_and_sign_out(self):
        self.login("resp")
        self.assertEqual(self.client.get("/").status_code, 200)
        self.post("/logout", {})
        self.assertEqual(self.client.get("/").status_code, 303)
        self.svc.repo.update_user(self.svc.repo.user_by_name("resp").id, disabled=True)
        self.assertEqual(self.login("resp").status_code, 401)

    def test_csrf_and_cross_site_posts_are_refused(self):
        self.login()
        self.assertEqual(self.client.post("/settings/general", data={"identifier_prefix": "X"}).status_code, 403)
        token = self.csrf()
        r = self.client.post("/settings/general", data={"csrf": token, "identifier_prefix": "X"},
                             headers={"origin": "https://evil.example"})
        self.assertEqual(r.status_code, 403)
        self.assertEqual(self.svc.config.identifier_prefix, "IR")

    def test_roles(self):
        self.login("view")
        self.assertEqual(self.client.get(f"/incidents/{self.inc.id}").status_code, 200)
        self.assertEqual(self.client.get("/settings/general").status_code, 403)
        self.assertEqual(self.post(f"/incidents/{self.inc.id}/tasks", {"title": "x"}).status_code, 403)
        self.login("resp")
        self.assertEqual(self.client.get("/settings/users").status_code, 403)
        self.assertEqual(self.post(f"/incidents/{self.inc.id}/tasks", {"title": "x"}).status_code, 303)

    # ---- incidents ------------------------------------------------------------------------

    def test_incident_pages_tasks_notes_and_retro(self):
        self.login("resp")
        r = self.post(f"/incidents/{self.inc.id}/tasks", {"title": "Reset passwords", "assignee": "U0OWN",
                                                          "due": "2026-12-04"})
        page = self.follow(r)
        self.assertIn("Reset passwords", page.text)
        task = self.svc.repo.tasks(self.inc.id)[0]
        self.assertEqual((task.created_by, task.assignee), ("web:resp", "U0OWN"))
        self.assertIn("Reset passwords", str(self.svc.slack.posts_to("C0INCIDENT")[-1]))
        self.follow(self.post(f"/tasks/{task.id}/done", {"done": "1"}))
        self.assertTrue(self.svc.repo.task(task.id).is_done)
        self.assertIn("owner", self.post(f"/incidents/{self.inc.id}/tasks", {"title": "y", "assignee": "bob"})
                      .headers["location"] + self.client.get(f"/incidents/{self.inc.id}?tab=tasks").text)

        self.follow(self.post(f"/incidents/{self.inc.id}/notes", {"text": "Sender <script>alert(1)</script> blocked"}))
        timeline = self.client.get(f"/incidents/{self.inc.id}?tab=timeline").text
        self.assertIn("&lt;script&gt;alert(1)&lt;/script&gt;", timeline)
        self.assertNotIn("<script>alert(1)", timeline)

        for tab in ("overview", "tasks", "timeline", "workflows", "retro"):
            self.assertEqual(self.client.get(f"/incidents/{self.inc.id}?tab={tab}").status_code, 200, tab)
        md = self.client.get(f"/incidents/{self.inc.id}/retro.md")
        self.assertIn("attachment", md.headers["content-disposition"])
        self.assertIn("# IR-1: Phishing of finance team", md.text)
        self.assertIn("- [x] Reset passwords", md.text)
        self.assertIn("\\<script\\>", md.text)  # recorded text cannot inject markup into the retro
        for path in ("/incidents?state=open&q=phishing", "/tasks?state=all", "/runs", "/account"):
            self.assertEqual(self.client.get(path).status_code, 200, path)
        self.assertEqual(self.client.get("/incidents/999").status_code, 404)

    # ---- settings -------------------------------------------------------------------------

    def general_form(self, **changes):
        form = {"identifier_prefix": "IR", "default_incident_type": "", "default_next_update_minutes": "60",
                "reminder_minutes_before": "0", "channel.prefix": "ir", "channel.date_format": "%Y-%m-%d",
                "channel.timezone": "America/Chicago", "channel.private": "on", "channel.set_topic": "on",
                "pin_kickoff_message": "on", "announce_channel": "", "slash_command": "/ir",
                "zoom.topic": "Incident bridge {identifier}", "web.public_url": "", "web.session_hours": "12",
                "title": ["Incident Response Plan"], "url": ["https://example.com/irp"]}
        form.update(changes)
        return form

    def test_general_settings_apply_live_and_keep_comments(self):
        self.login()
        r = self.post("/settings/general", self.general_form(identifier_prefix="SEC"), "/settings/general")
        self.assertEqual(r.status_code, 303, r.text[:400])
        self.assertEqual(self.svc.config.identifier_prefix, "SEC")  # applied without a restart
        self.assertEqual(self.svc.config.default_bookmarks[0].title, "Incident Response Plan")
        text = self.config_path.read_text(encoding="utf-8")
        self.assertIn("# Our incident settings. This comment must survive", text)
        self.assertIn("# the main playbook", text)
        self.assertIn("identifier_prefix: SEC", text)
        revisions = self.svc.repo.revisions("config")
        self.assertEqual([r.actor for r in revisions], ["web:admin", "(file)"])  # newest first, with a baseline
        self.assertEqual(revisions[1].content, CONFIG_YAML)
        self.assertIn("SEC-1", self.svc.timeline(self.inc.id))

        r = self.post("/settings/general", self.general_form(slash_command="/incident"), "/settings/general")
        self.assertIn("Restart FirstResponder", self.follow(r).text)

    def test_bad_settings_change_nothing(self):
        self.login()
        before = self.config_path.read_text(encoding="utf-8")
        r = self.post("/settings/general", self.general_form(**{"channel.timezone": "Mars/Olympus"}),
                      "/settings/general")
        self.assertEqual(r.status_code, 200)
        self.assertIn("not a known time zone", r.text)
        r = self.post("/settings/catalog/severities", {"name": ["A", "B"], "slug": ["sev1", "sev1"], "emoji": ["", ""]},
                      "/settings/catalog")
        self.assertIn("same slug", self.follow(r).text)
        self.assertEqual(self.config_path.read_text(encoding="utf-8"), before)
        self.assertEqual(self.svc.config.identifier_prefix, "IR")

    def test_catalog_keeps_slugs_in_use(self):
        self.login()
        r = self.post("/settings/catalog/severities", {"name": ["Only"], "slug": ["sev2"], "emoji": [""]},
                      "/settings/catalog")
        self.assertIn("Still in use", self.follow(r).text)
        r = self.post("/settings/catalog/severities",
                      {"name": ["SEV1 - Critical", "SEV2 - High", "SEV3"], "slug": ["sev1", "sev2", ""],
                       "emoji": ["fire", "", ""]}, "/settings/catalog")
        self.follow(r)
        self.assertEqual([s.slug for s in self.svc.config.severities], ["sev1", "sev2", "sev3"])
        self.assertEqual(self.svc.config.severity_emoji("sev1"), ":fire:")

    def test_incident_types(self):
        self.login()
        r = self.post("/settings/types/new", {"slug": "Data Breach", "name": "Data breach",
                                              "invite_users": "U0LEGAL\nlegal@example.com", "invite_groups": "",
                                              "title": ["Breach playbook"], "url": ["https://example.com/b"],
                                              "zoom": "on"}, "/settings/types")
        self.follow(r)
        t = self.svc.config.incident_type("data-breach")
        self.assertEqual((t.name, t.invite_users, t.bookmarks[0].title), ("Data breach", ("U0LEGAL",
                                                                                          "legal@example.com"),
                                                                           "Breach playbook"))
        r = self.post("/settings/types/new", {"slug": "x", "name": "X", "invite_users": "@alex"}, "/settings/types")
        self.assertIn("Slack user ID", self.follow(r).text)
        self.assertIn("is used by", self.follow(self.post("/settings/types/security/delete", {}, "/settings/types")).text)
        self.follow(self.post("/settings/types/phishing/delete", {}, "/settings/types"))
        self.assertIsNone(self.svc.config.incident_type("phishing"))
        self.assertIn("# the main playbook", self.config_path.read_text(encoding="utf-8"))

    def test_custom_fields_editor(self):
        self.login()
        r = self.post("/settings/fields/new", {
            "slug": "phish_sender", "name": "Phishing sender", "type": "text", "form_declare": "on",
            "form_update": "on", "required_declare": "on", "when_types": ["security"],
            "when_field": ["attack_vector"], "when_values": ["Phishing"], "show_on_pinned_message": "on"},
            "/settings/fields")
        self.follow(r)
        f = self.svc.config.custom_field("phish_sender")
        self.assertEqual((f.required_on, f.incident_types, f.when_fields),
                         (("declare",), ("security",), (("attack_vector", ("Phishing",)),)))
        self.assertEqual(self.client.get("/settings/fields/phish_sender").status_code, 200)
        # A controller must stay above the fields that depend on it.
        r = self.post("/settings/fields/phish_sender/move", {"direction": "up"}, "/settings/fields")
        self.assertIn("defined above", self.follow(r).text)
        # A field a workflow uses cannot be deleted.
        r = self.post("/settings/fields/attack_vector/delete", {}, "/settings/fields")
        self.assertIn("error", self.follow(r).text)
        self.assertIsNotNone(self.svc.config.custom_field("attack_vector"))
        self.follow(self.post("/settings/fields/phish_sender/delete", {}, "/settings/fields"))
        self.assertIsNone(self.svc.config.custom_field("phish_sender"))

    def test_workflow_editor(self):
        self.login()
        page = "/settings/workflows/new"
        new = WORKFLOW.replace("tag-vector", "second").replace("[manual]", "[incident.declared]")
        r = self.post(page, {"filename": "second", "text": new, "do": "save"}, page)
        self.follow(r)
        self.assertEqual(sorted(w.id for w in self.engine.workflows), ["second", "tag-vector"])  # live
        self.assertTrue((self.config_path.parent / "workflows" / "second.yaml").is_file())

        r = self.post(page, {"filename": "third", "text": new, "do": "save"}, page)  # duplicate id
        self.assertEqual(r.status_code, 400)
        self.assertIn("two workflows have the id", r.text)
        self.assertFalse((self.config_path.parent / "workflows" / "third.yaml").exists())

        r = self.post("/settings/workflows/tag.yaml", {"text": WORKFLOW, "do": "test", "incident": str(self.inc.id)},
                      "/settings/workflows/tag.yaml")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Dry run", r.text)
        self.assertIn("incident.set_field", r.text)

        self.follow(self.post("/settings/workflows/second.yaml/toggle", {"id": "second", "enabled": "0"},
                              "/settings/workflows"))
        self.assertFalse(next(w for w in self.engine.workflows if w.id == "second").enabled)
        self.assertEqual(self.client.get("/settings/workflows").status_code, 200)
        self.follow(self.post("/settings/workflows/second.yaml/delete", {}, "/settings/workflows"))
        self.assertEqual([w.id for w in self.engine.workflows], ["tag-vector"])
        self.assertEqual(self.post("/settings/workflows/..%2Fevil.yaml", {"text": "x"}, page).status_code in (303, 400, 404),
                         True)

    def test_yaml_editor_history_and_restore(self):
        self.login()
        r = self.post("/settings/yaml", {"text": "identifier_prefix: [unclosed"}, "/settings/yaml")
        self.assertEqual(r.status_code, 400)
        r = self.post("/settings/yaml", {"text": CONFIG_YAML.replace("prefix: IR", "prefix: OPS")}, "/settings/yaml")
        self.follow(r)
        self.assertEqual(self.svc.config.identifier_prefix, "OPS")
        baseline = self.svc.repo.revisions("config")[-1]
        self.assertEqual(self.client.get(f"/settings/history/{baseline.id}").status_code, 200)
        self.follow(self.post(f"/settings/history/{baseline.id}/restore", {}, "/settings/history"))
        self.assertEqual(self.svc.config.identifier_prefix, "IR")
        self.assertEqual(self.config_path.read_text(encoding="utf-8"), CONFIG_YAML)
        self.assertIn("Restored revision", self.client.get("/settings/history").text)

    def test_webhook_needs_its_secret_in_the_environment(self):
        self.login()
        form = {"name": "siem", "url": "https://siem.example.com/x", "secret_env": "WEBHOOK_SIEM_SECRET"}
        r = self.post("/settings/webhooks", form, "/settings/webhooks")
        self.assertIn("Set WEBHOOK_SIEM_SECRET in .env", self.follow(r).text)
        self.runtime.env = {"WEBHOOK_SIEM_SECRET": "s3cret"}
        self.follow(self.post("/settings/webhooks", {**form, "event_incident.declared": "on"}, "/settings/webhooks"))
        self.assertEqual(self.svc.config.webhooks[0].events, ("incident.declared",))
        self.assertNotIn("s3cret", self.config_path.read_text(encoding="utf-8"))

    def test_api_keys_and_users(self):
        self.login()
        page = self.follow(self.post("/settings/apikeys", {"name": "soar", "write": "on"}, "/settings/apikeys"))
        token = re.search(r'id="secret-value">(fr_[^<]+)<', page.text).group(1)
        self.assertNotIn(token, self.client.get("/settings/apikeys").text)  # shown once
        self.assertEqual(self.client.get("/api/v1/incidents", headers={"Authorization": f"Bearer {token}"}).status_code,
                         200)

        page = self.follow(self.post("/settings/users", {"username": "newbie", "role": "viewer"}, "/settings/users"))
        self.assertIn("Password for newbie", page.text)
        admin = self.svc.repo.user_by_name("admin")
        r = self.post(f"/settings/users/{admin.id}", {"do": "role", "role": "viewer"}, "/settings/users")
        self.assertIn("at least one active admin", self.follow(r).text)
        self.assertEqual(self.svc.repo.user_by_name("admin").role, "admin")
        resp = self.svc.repo.user_by_name("resp")
        self.follow(self.post(f"/settings/users/{resp.id}", {"do": "disable"}, "/settings/users"))
        self.assertTrue(self.svc.repo.user_by_name("resp").disabled)


class AuthUnitTest(unittest.TestCase):
    def test_passwords(self):
        stored = auth.hash_password(PASSWORD)
        self.assertTrue(stored.startswith("scrypt$"))
        self.assertNotIn(PASSWORD, stored)
        self.assertTrue(auth.check_password(PASSWORD, stored))
        self.assertFalse(auth.check_password("nope", stored))
        self.assertFalse(auth.check_password(PASSWORD, "garbage"))
        repo = Repository()
        for name, pw, role in (("Bad Name", PASSWORD, "admin"), ("ok", "short", "admin"),
                               ("ok", PASSWORD, "root"), ("alex", "alex-is-my-password", "viewer")):
            with self.assertRaises(auth.AuthError):
                auth.create_user(repo, name, pw, role, now=NOW)

    def test_sessions_expire(self):
        from datetime import timedelta

        repo = Repository()
        user = auth.create_user(repo, "a", PASSWORD, "admin", now=NOW)
        token = auth.start_session(repo, user, now=NOW, hours=1)
        self.assertEqual(auth.lookup_session(repo, token, now=NOW)[0].username, "a")
        self.assertEqual(auth.lookup_session(repo, token, now=NOW + timedelta(hours=2)), (None, None))
        self.assertEqual(auth.lookup_session(repo, "made-up", now=NOW), (None, None))
        auth.set_password(repo, user, "another long password")
        self.assertEqual(auth.lookup_session(repo, token, now=NOW), (None, None))  # signed out everywhere


class RuntimeUnitTest(unittest.TestCase):
    def test_restart_needed_and_zoom_check(self):
        from firstresponder.config import ConfigError, parse_config

        svc = IncidentService(config=parse_config({}), repo=Repository(), slack=FakeSlack(), zoom=None)
        rt = Runtime(config_path=Path(tempfile.gettempdir()) / "nothing.yaml", service=svc, env={})
        self.assertEqual(rt.apply_config(parse_config({"slash_command": "/inc"})),
                         ["Restart FirstResponder to apply the slash command (also change it in the Slack app)."])
        with self.assertRaises(ConfigError):
            rt.apply_config(parse_config({"zoom": {"enabled": True}}))
        self.assertEqual(svc.config.slash_command, "/inc")  # the failed change left the last good config


if __name__ == "__main__":
    unittest.main()
