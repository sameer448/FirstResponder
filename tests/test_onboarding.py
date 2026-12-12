"""First run: starter packs, setup, doctor, and practice incidents (drills)."""

import contextlib
import io
import json
import os
import re
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock
from urllib.parse import parse_qs, urlsplit

import yaml

from firstresponder import commands, forms, metrics, onboarding
from firstresponder.config import load_config, parse_config
from firstresponder.db import Repository
from firstresponder.events import EventBus
from firstresponder.onboarding import (SetupOptions, check_slack, install_starter, manifest_link, required_secrets,
                                       run_doctor, run_setup, update_env)
from firstresponder.workflows import WorkflowEngine, load_workflows, parse_workflow
from firstresponder.wftest import strict_problems

from .fakes import NOW
from .test_fields import FIELD_CONFIG, declare_state
from .test_service import declaration, make

GOOD_BOT, GOOD_APP = "xoxb-good", "xapp-good"
ALL_SCOPES = ",".join(onboarding.REQUIRED_SCOPES + tuple(onboarding.OPTIONAL_SCOPES))


class Resp(dict):
    def __init__(self, data, headers=None):
        super().__init__(data)
        self.headers = headers or {}


class SlackErr(Exception):
    def __init__(self, code):
        super().__init__(code)
        self.response = {"ok": False, "error": code}


class FakeClient:
    """Stands in for slack_sdk.WebClient(token=...)."""

    def __init__(self, token, *, scopes=ALL_SCOPES, sent=None):
        self.token, self.scopes, self.sent = token, scopes, sent if sent is not None else []

    def auth_test(self):
        if self.token != GOOD_BOT:
            raise SlackErr("invalid_auth")
        return Resp({"ok": True, "team": "Acme", "user_id": "U0BOT"}, {"x-oauth-scopes": self.scopes})

    def apps_connections_open(self, app_token):
        if app_token != GOOD_APP:
            raise SlackErr("invalid_auth")
        return {"ok": True, "url": "wss://example"}

    def users_lookupByEmail(self, email):
        if email == "sam@acme.test":
            return {"user": {"id": "U0SAM"}}
        raise SlackErr("users_not_found")

    def chat_postMessage(self, **kw):
        self.sent.append(kw)
        return {"ok": True}


def factory(sent=None, scopes=ALL_SCOPES):
    return lambda token: FakeClient(token, scopes=scopes, sent=sent)


class StarterPackTest(unittest.TestCase):
    def test_both_packs_work_without_edits(self):
        for pack in onboarding.PACKS:
            with self.subTest(pack):
                d = onboarding.STARTER_DIR / pack
                config = load_config(str(d / "firstresponder.yaml"))
                workflows = load_workflows(d / "workflows", config)
                self.assertEqual(strict_problems(workflows, config), [])
                self.assertEqual(required_secrets(config, workflows), {})   # nothing enabled needs a key
                self.assertTrue(config.web.enabled)
                self.assertTrue(any(w.enabled for w in workflows))
                self.assertFalse([w.id for w in workflows if w.enabled and any(
                    s.action in ("pagerduty.event", "opsgenie.alert", "http.request", "jira.create_issue")
                    for s in w.steps)])
                # Values only (comments may show examples): no placeholder links or made-up Slack IDs.
                values = json.dumps([yaml.safe_load(p.read_text(encoding="utf-8")) for p in d.rglob("*.yaml")])
                self.assertNotRegex(values, r"example\.com|\bU0[0-9A-Z]{4,}|\bC0[0-9A-Z]{4,}")

    def test_security_pack_adds_security_types_and_materiality(self):
        config = load_config(str(onboarding.STARTER_DIR / "security" / "firstresponder.yaml"))
        self.assertTrue({"phishing", "account-compromise", "ransomware", "data-breach"}
                        <= {t.slug for t in config.incident_types})
        self.assertIn("legal", {r.slug for r in config.roles})
        self.assertIsNotNone(config.form("materiality"))


class FilesTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_install_writes_the_starter_with_answers_and_keeps_comments(self):
        path = self.dir / "firstresponder.yaml"
        done = install_starter("general", path, timezone="Europe/Berlin", invites={"security": ["oncall@acme.test",
                               "U0SEC1"], "outage": ["U0OPS1"]}, docker=True, port=8790)
        self.assertEqual(len(done), 2)
        config = load_config(str(path))
        self.assertEqual(config.timezone, "Europe/Berlin")
        invited = {t.slug: t.invite_users for t in config.incident_types}
        self.assertEqual(invited, {"outage": ("U0OPS1",), "security": ("oncall@acme.test", "U0SEC1"), "data": (),
                                   "other": ()})            # per incident type; the rest stay empty
        self.assertEqual(config.api.port, 8790)
        self.assertEqual(config.api.host, "0.0.0.0")
        self.assertIn("# FirstResponder settings", path.read_text(encoding="utf-8"))
        self.assertTrue((self.dir / "workflows" / "sev1-heads-up.yaml").exists())

    def test_install_never_overwrites_without_force(self):
        path = self.dir / "firstresponder.yaml"
        path.write_text("mine: true\n", encoding="utf-8")
        (self.dir / "workflows").mkdir()
        (self.dir / "workflows" / "retro-reminder.yaml").write_text("# mine\n", encoding="utf-8")
        done = install_starter("security", path)
        self.assertIn("kept your firstresponder.yaml", done)
        self.assertEqual(path.read_text(encoding="utf-8"), "mine: true\n")
        self.assertEqual((self.dir / "workflows" / "retro-reminder.yaml").read_text(encoding="utf-8"), "# mine\n")
        install_starter("security", path, force=True)
        self.assertIn("security-team starter", path.read_text(encoding="utf-8"))

    def test_update_env_keeps_other_lines(self):
        env = self.dir / ".env"
        env.write_text("# keep me\nZOOM_ACCOUNT_ID=z\nSLACK_BOT_TOKEN=old\n", encoding="utf-8")
        update_env(env, {"SLACK_BOT_TOKEN": "new", "SLACK_APP_TOKEN": "a"})
        self.assertEqual(env.read_text(encoding="utf-8"),
                         "# keep me\nZOOM_ACCOUNT_ID=z\nSLACK_BOT_TOKEN=new\nSLACK_APP_TOKEN=a\n")

    def test_manifest_link_carries_the_manifest(self):
        query = parse_qs(urlsplit(manifest_link()).query)
        self.assertEqual(query["new_app"], ["1"])
        manifest = json.loads(query["manifest_json"][0])
        self.assertTrue(manifest["settings"]["socket_mode_enabled"])
        self.assertIn("chat:write", manifest["oauth_config"]["scopes"]["bot"])


class SlackCheckTest(unittest.TestCase):
    def test_good_tokens(self):
        result = check_slack(GOOD_BOT, GOOD_APP, factory())
        self.assertTrue(result.ok)
        self.assertEqual((result.team, result.missing, result.optional_missing), ("Acme", [], {}))

    def test_problems_are_explained(self):
        self.assertIn("should start with xoxb-", check_slack("xapp-x", GOOD_APP, factory()).problems[0])
        self.assertIn("refused the bot token (invalid_auth)", check_slack("xoxb-bad", GOOD_APP, factory()).problems[0])
        self.assertIn("app-level token", check_slack(GOOD_BOT, "xapp-bad", factory()).problems[0])
        result = check_slack(GOOD_BOT, GOOD_APP, factory(scopes="commands,chat:write"))
        self.assertFalse(result.ok)
        self.assertIn("groups:write", result.missing)
        self.assertIn("users:read.email", result.optional_missing)


class SetupTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.config_path = self.dir / "firstresponder.yaml"
        self.out = []
        self.sent = []
        self.repos = []

    def tearDown(self):
        for repo in self.repos:
            repo.engine.dispose()
        self.tmp.cleanup()

    def repo(self, url):
        repo = Repository(f"sqlite:///{self.dir / 'fr.db'}")
        self.repos.append(repo)
        return repo

    def setup_run(self, *, answers=(), secrets=(), env=None, **kw):
        answers, secrets = list(answers), list(secrets)
        opts = SetupOptions(config_path=self.config_path, **kw)
        return run_setup(opts, ask=lambda _: answers.pop(0), ask_secret=lambda _: secrets.pop(0),
                         out=self.out.append, client_factory=factory(self.sent), env=env or {},
                         repo_factory=self.repo, now=NOW)

    def test_non_interactive_setup_gets_everything_ready(self):
        code = self.setup_run(pack="security", bot_token=GOOD_BOT, app_token=GOOD_APP, email="Sam@Acme.test",
                              timezone="America/New_York", interactive=False)
        self.assertEqual(code, 0, "\n".join(self.out))
        config = load_config(str(self.config_path))
        self.assertEqual(config.identifier_prefix, "SEC")
        env = (self.dir / ".env").read_text(encoding="utf-8")
        self.assertIn(f"SLACK_BOT_TOKEN={GOOD_BOT}", env)
        self.assertIn(f"SLACK_APP_TOKEN={GOOD_APP}", env)
        repo = self.repos[-1]
        [user] = repo.users()
        self.assertEqual((user.username, user.role, user.email, user.slack_user_id), ("sam", "admin", "sam@acme.test", "U0SAM"))
        output = "\n".join(self.out)
        password = re.search(r"Password \(shown once.*\): (\S+)", output).group(1)
        from firstresponder.web import auth
        self.assertTrue(auth.check_password(password, user.password_hash))
        self.assertNotIn(GOOD_BOT, output)                            # tokens are never printed
        [welcome] = self.sent
        self.assertEqual(welcome["channel"], "U0SAM")
        self.assertIn("/ir drill", welcome["text"])
        self.assertIn("http://127.0.0.1:8080", welcome["text"])

    def test_interactive_setup_asks_and_retries_bad_tokens(self):
        code = self.setup_run(answers=["general", "", ""], secrets=["xoxb-bad", GOOD_APP, GOOD_BOT, GOOD_APP])
        self.assertEqual(code, 0, "\n".join(self.out))
        output = "\n".join(self.out)
        self.assertIn("api.slack.com/apps?new_app=1&manifest_json=", output)
        self.assertIn("refused the bot token", output)
        self.assertEqual(self.repos[-1].users()[0].username, "admin")
        self.assertEqual(self.sent, [])                                  # no email given: no welcome

    def test_bad_tokens_stop_setup_before_writing_anything(self):
        code = self.setup_run(pack="general", bot_token="xoxb-bad", app_token=GOOD_APP, interactive=False)
        self.assertEqual(code, 1)
        self.assertFalse(self.config_path.exists())
        self.assertFalse((self.dir / ".env").exists())

    def test_postgres_writes_separate_secrets_and_defers_the_login(self):
        code = self.setup_run(pack="general", bot_token=GOOD_BOT, app_token=GOOD_APP, email="",
                              postgres=True, interactive=False, env={"FIRSTRESPONDER_IN_DOCKER": "1"})
        self.assertEqual(code, 0, "\n".join(self.out))
        env = (self.dir / ".env").read_text(encoding="utf-8")
        pg = (self.dir / "postgres.env").read_text(encoding="utf-8")
        password = re.search(r"POSTGRES_PASSWORD=(\S+)", pg).group(1)
        self.assertIn(f"DATABASE_URL=postgresql+psycopg://firstresponder:{password}@db/firstresponder", env)
        self.assertNotIn("SLACK", pg)                                    # the database never sees the tokens
        self.assertEqual(self.repos, [])                                 # nothing connected to a database
        self.assertIn("user create admin", "\n".join(self.out))
        self.assertEqual(load_config(str(self.config_path)).api.host, "0.0.0.0")


class DoctorTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.dir = Path(self.tmp.name)
        self.config_path = self.dir / "firstresponder.yaml"
        install_starter("general", self.config_path)
        self.db = f"sqlite:///{self.dir / 'fr.db'}"
        self.env = {"SLACK_BOT_TOKEN": GOOD_BOT, "SLACK_APP_TOKEN": GOOD_APP, "DATABASE_URL": self.db}

    def tearDown(self):
        self.tmp.cleanup()

    def doctor(self, env=None, scopes=ALL_SCOPES):
        out = []
        code = run_doctor(self.config_path, env=self.env if env is None else env, client_factory=factory(scopes=scopes),
                          out=out.append)
        return code, "\n".join(out)

    def with_user(self):
        from firstresponder.web import auth

        repo = Repository(self.db)
        auth.create_user(repo, "admin", "correct horse battery", "admin", now=NOW)
        repo.engine.dispose()

    def test_a_good_setup_passes(self):
        self.with_user()
        code, out = self.doctor()
        self.assertEqual(code, 0, out)
        self.assertIn("Everything FirstResponder needs is in place", out)
        self.assertIn("WARN  web.public_url is not set", out)

    def test_problems_fail_with_a_fix(self):
        self.with_user()
        code, out = self.doctor(env={"DATABASE_URL": self.db})
        self.assertEqual(code, 1)
        self.assertIn("Run: python -m firstresponder setup", out)
        page = self.dir / "workflows" / "page-on-call.yaml"
        page.write_text(page.read_text(encoding="utf-8").replace("enabled: false", "enabled: true"), encoding="utf-8")
        code, out = self.doctor()
        self.assertIn("FAIL  PAGERDUTY_ROUTING_KEY is not set", out)

    def test_web_ui_without_accounts_and_missing_settings(self):
        Repository(self.db).engine.dispose()
        code, out = self.doctor()
        self.assertEqual(code, 1)
        self.assertIn("no accounts", out)
        self.config_path.unlink()
        code, out = self.doctor()
        self.assertIn("No settings file", out)


class RunWithoutSetupTest(unittest.TestCase):
    def test_run_without_tokens_opens_the_setup_wizard_and_writes_nothing(self):
        from firstresponder.__main__ import main

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "firstresponder.yaml"
            env = {k: v for k, v in os.environ.items() if not k.startswith("SLACK_")}
            env.update(FIRSTRESPONDER_CONFIG=str(path), DATABASE_URL=f"sqlite:///{Path(tmp) / 'fr.db'}")
            # Never read a real .env (it would hold real tokens and start a real bot).
            with mock.patch.dict(os.environ, env, clear=True), \
                    mock.patch("firstresponder.__main__.load_dotenv"), \
                    mock.patch("firstresponder.web.setup_wizard.serve_setup",
                               side_effect=SystemExit("wizard")) as wizard, \
                    self.assertRaisesRegex(SystemExit, "wizard"):
                main(["run"])
            wizard.assert_called_once()
            self.assertEqual(wizard.call_args.args[0], path)
            self.assertFalse(path.exists())

    def test_a_port_in_use_is_skipped(self):
        import socket

        with socket.socket() as busy:
            busy.bind(("127.0.0.1", 0))
            busy.listen(1)
            taken = busy.getsockname()[1]
            self.assertNotEqual(onboarding.free_port("127.0.0.1", taken), taken)


class DrillTest(unittest.TestCase):
    def test_a_drill_disturbs_nobody(self):
        svc, _ = make()
        inc = svc.declare(declaration(drill=True), "U0DECLARER")
        self.assertTrue(svc.repo.get(inc.id).is_drill)
        s = svc.slack
        self.assertIn("drill", s.called("conversations_create")[0]["name"])
        invited = ",".join(c["users"] for c in s.called("conversations_invite"))
        self.assertEqual(invited, "U0DECLARER")                          # the type's responders are not invited
        self.assertEqual(s.posts_to("C0ANNOUNCE"), [])                    # no announcement
        kickoff = json.dumps(s.posts_to("C0INCIDENT")[0]["blocks"])
        self.assertIn("PRACTICE", kickoff)
        self.assertIn("practice incident", kickoff)

    def test_a_drill_never_calls_outside_services(self):
        svc, clock = make()
        svc.events = EventBus(svc.repo, svc.config, clock=clock)

        class Http:
            requests = []

            def post(self, *a, **kw):
                self.requests.append(a)
                return type("R", (), {"status_code": 202})()

        http = Http()
        wf = parse_workflow(yaml.safe_load("""
            id: page
            triggers: [incident.declared]
            steps:
              - {action: pagerduty.event, routing_key_env: PD, summary: x}
              - {action: incident.add_note, text: paged}
        """), svc.config)
        engine = WorkflowEngine(workflows=[wf], service=svc, session=http, submit=lambda fn, *a: fn(*a),
                                clock=clock, env={"PD": "k"})
        svc.events.subscribe(engine.on_event)
        drill = svc.declare(declaration(drill=True), "U0DECLARER")
        run = svc.repo.runs(incident_id=drill.id)[0]
        self.assertEqual(run.status, "succeeded")
        self.assertEqual([s["status"] for s in run.steps], ["skipped", "succeeded"])
        self.assertEqual(http.requests, [])
        svc.declare(declaration(), "U0DECLARER")                          # a real incident does page
        self.assertEqual(len(http.requests), 1)

    def test_drills_are_left_out_of_the_metrics(self):
        svc, _ = make()
        svc.declare(declaration(), "U0A")
        svc.declare(declaration(drill=True), "U0A")
        data = metrics.Inputs(incidents=svc.repo.list_incidents(limit=100), tasks=[], retros=[])
        result = metrics.compute(data, now=NOW + timedelta(minutes=1), days=30, config=svc.config)
        self.assertEqual(result["headline"]["declared"], 1)
        rows = list(metrics.incident_rows(data, now=NOW + timedelta(minutes=1), days=30, config=svc.config))
        self.assertEqual(len(rows), 1)

    def test_ir_drill_opens_the_practice_form_and_its_submission_makes_a_drill(self):
        svc, _ = make()
        opened = []

        class Client:
            def views_open(self, trigger_id, view):
                opened.append(view)

        commands.handle_command({"text": "drill", "user_id": "U0A", "channel_id": "C0X", "trigger_id": "T"},
                                client=Client(), respond=lambda _: None, service=svc, config=svc.config, now=NOW)
        [view] = opened
        self.assertEqual(view["private_metadata"], "drill")
        self.assertEqual(view["title"]["text"], "Start a practice drill")

        svc, _ = make(FIELD_CONFIG)
        acks = []
        commands.handle_submission(forms.DECLARE, {"state": {"values": declare_state()}, "private_metadata": "drill"},
                                   "U0A", service=svc, config=svc.config, now=NOW, ack=lambda **kw: acks.append(kw),
                                   notify=lambda _: None)
        self.assertEqual(acks, [{}])
        self.assertTrue(svc.repo.list_incidents(limit=5)[0].is_drill)


if __name__ == "__main__":
    unittest.main()
