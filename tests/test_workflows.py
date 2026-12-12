"""Phase 3: workflows as YAML."""

import contextlib
import io
import os
import tempfile
import textwrap
import unittest
from datetime import timedelta
from pathlib import Path
from unittest import mock

import yaml
from fastapi.testclient import TestClient

from firstresponder import events, forms
from firstresponder.__main__ import main
from firstresponder.api import create_api
from firstresponder.apikeys import create_key
from firstresponder.commands import handle_command
from firstresponder.config import parse_config
from firstresponder.events import EventBus
from firstresponder.forms import Update
from firstresponder.workflows import (Rule, WorkflowEngine, WorkflowError, check, conditions_hold, load_workflows,
                                      parse_workflow)

from .fakes import NOW
from .test_fields import FIELD_CONFIG, declare_state
from .test_service import make

ESCALATE = """
id: sev1-security
name: Escalate SEV1 security incidents
triggers: [incident.declared, incident.severity_changed]
when:
  match: all
  rules:
    - {field: incident.type, is: security}
    - {field: incident.severity, is: sev1}
steps:
  - action: slack.invite
    users: [U0CISO, "{{ incident.custom_fields.legal_contact }}"]
  - action: slack.post_message
    text: "SEV1: {{ incident.name }} led by {{ incident.lead | mention }} in {{ incident.slack_channel.id | channel }}"
  - action: incident.set_field
    field: customer_impact
    value: true
  - action: incident.add_note
    text: "Escalated by {{ workflow.name }} after {{ event.type }}"
  - action: http.request
    url: https://pager.example.com/v1/events
    connection: pager
    headers_from_env: {Authorization: PAGER_TOKEN}
    json:
      summary: "{{ incident.identifier }} {{ incident.name }}"
      severity: "{{ incident.severity.slug }}"
      systems: "{{ incident.custom_fields.affected_systems | join(', ') }}"
"""

REACT_TO_FIELDS = """
id: field-watcher
triggers: [incident.custom_field_changed]
steps:
  - action: slack.post_message
    text: "field changed"
"""


def wf(text: str, config=None):
    return parse_workflow(yaml.safe_load(textwrap.dedent(text)), config or parse_config(FIELD_CONFIG), "test.yaml")


class FakeHTTP:
    def __init__(self, status=200):
        self.status = status
        self.requests = []

    def request(self, method, url, **kw):
        self.requests.append({"method": method, "url": url, **kw})
        return type("R", (), {"status_code": self.status})()


def setup_engine(*texts, http_status=200, env=None):
    svc, clock = make(FIELD_CONFIG)
    bus = EventBus(svc.repo, svc.config, clock=clock)
    svc.events = bus
    http = FakeHTTP(http_status)
    engine = WorkflowEngine(workflows=[wf(t, svc.config) for t in texts], service=svc, session=http,
                            submit=lambda fn, *a: fn(*a), clock=clock,
                            env=env if env is not None else {"PAGER_TOKEN": "Token s3cret"})
    bus.subscribe(engine.on_event)
    return svc, engine, http, clock


def declare(svc, **state_overrides):
    decl, errors = forms.parse_declare(declare_state(**state_overrides), svc.config, NOW)
    assert not errors, errors
    return svc.declare(decl, "U0DECLARER")


class ValidationTest(unittest.TestCase):
    def test_example_parses(self):
        w = wf(ESCALATE)
        self.assertEqual((w.id, w.triggers, len(w.rules), len(w.steps)),
                         ("sev1-security", ("incident.declared", "incident.severity_changed"), 2, 5))
        self.assertEqual(w.steps[4].params["method"], "POST")

    def test_mistakes_are_caught_with_a_useful_message(self):
        base = {"id": "x", "triggers": ["incident.declared"], "steps": [{"action": "incident.add_note", "text": "t"}]}
        cases = {
            "use 'triggers:'": {**base, True: ["incident.declared"]},
            "id must be": {**base, "id": "Bad Id"},
            "triggers must list": {**base, "triggers": ["incident.exploded"]},
            "unknown action": {**base, "steps": [{"action": "slack.nuke"}]},
            "missing ['text']": {**base, "steps": [{"action": "incident.add_note"}]},
            "unknown keys ['colour']": {**base, "steps": [{"action": "incident.add_note", "text": "t", "colour": 1}]},
            "template error": {**base, "steps": [{"action": "incident.add_note", "text": "{{ incident.name "}]},
            "exactly one operator": {**base, "when": {"rules": [{"field": "incident.severity", "equals": "sev1"}]}},
            "are not valid for incident.severity": {**base, "when": {"rules": [{"field": "incident.severity", "is": "SEV-1"}]}},
            "are not options of attack_vector": {**base, "when": {"rules": [
                {"field": "incident.custom_fields.attack_vector", "is": "Aliens"}]}},
            "no custom field 'nope'": {**base, "steps": [{"action": "incident.set_field", "field": "nope", "value": 1}]},
            "unknown role 'janitor'": {**base, "steps": [{"action": "incident.assign_role", "role": "janitor", "user": "U1"}]},
            "must be a fixed https": {**base, "steps": [{"action": "http.request", "url": "http://evil.example.com"}]},
            "must start with incident. or event.": {**base, "when": {"rules": [{"field": "os.environ", "is": "x"}]}},
            "'incident' or a Slack channel ID": {**base, "steps": [
                {"action": "slack.post_message", "text": "t", "channel": "#general"}]},
        }
        config = parse_config(FIELD_CONFIG)
        for expected, raw in cases.items():
            with self.subTest(expected=expected):
                with self.assertRaises(WorkflowError) as ctx:
                    parse_workflow(raw, config, "f.yaml")
                self.assertIn(expected, str(ctx.exception))

    def test_load_directory(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "a.yaml").write_text(ESCALATE, encoding="utf-8")
            (d / "b.yml").write_text(REACT_TO_FIELDS + "\n---\n" + REACT_TO_FIELDS.replace("field-watcher", "w2"),
                                     encoding="utf-8")
            (d / "notes.txt").write_text("ignored", encoding="utf-8")
            loaded = load_workflows(d, parse_config(FIELD_CONFIG))
            self.assertEqual([w.id for w in loaded], ["sev1-security", "field-watcher", "w2"])
            (d / "c.yaml").write_text(REACT_TO_FIELDS, encoding="utf-8")
            with self.assertRaisesRegex(WorkflowError, "two workflows have the id"):
                load_workflows(d, parse_config(FIELD_CONFIG))
            (d / "c.yaml").write_text("id: [unclosed", encoding="utf-8")
            with self.assertRaisesRegex(WorkflowError, "c.yaml: not valid YAML"):
                load_workflows(d, parse_config(FIELD_CONFIG))
        self.assertEqual(load_workflows(Path("does-not-exist"), parse_config(FIELD_CONFIG)), ())


class ConditionTest(unittest.TestCase):
    CTX = {"incident": {"severity": {"slug": "sev1", "name": "SEV1"}, "custom_fields": {
        "affected_systems": ["Email", "VPN"], "users_affected": 40, "customer_impact": False}},
        "event": {"data": {"to": "sev1"}}}

    def test_operators(self):
        cases = [
            ("incident.severity", "is", "sev1", True), ("incident.severity", "is", ["sev2", "sev1"], True),
            ("incident.severity", "is_not", "sev1", False),
            ("incident.custom_fields.affected_systems", "contains_any", ["VPN", "Cloud"], True),
            ("incident.custom_fields.affected_systems", "contains_all", ["VPN", "Cloud"], False),
            ("incident.custom_fields.affected_systems", "contains_none", ["Cloud"], True),
            ("incident.custom_fields.affected_systems", "is", ["VPN", "Email"], True),
            ("incident.custom_fields.users_affected", "gte", 40, True),
            ("incident.custom_fields.users_affected", "gt", 40, False),
            ("incident.custom_fields.users_affected", "lt", 100, True),
            ("incident.custom_fields.customer_impact", "is", False, True),
            ("incident.custom_fields.missing", "is_set", False, True),
            ("incident.custom_fields.missing", "gt", 1, False),
            ("event.data.to", "is", "sev1", True),
        ]
        for path, op, value, expected in cases:
            with self.subTest(path=path, op=op, value=value):
                self.assertEqual(check(Rule(path, op, value), self.CTX), expected)

    def test_match_modes(self):
        yes, no = Rule("incident.severity", "is", "sev1"), Rule("incident.severity", "is", "sev4")
        self.assertTrue(conditions_hold("all", (yes,), self.CTX))
        self.assertFalse(conditions_hold("all", (yes, no), self.CTX))
        self.assertTrue(conditions_hold("any", (yes, no), self.CTX))
        self.assertTrue(conditions_hold("none", (no,), self.CTX))
        self.assertTrue(conditions_hold("all", (), self.CTX))


class EngineTest(unittest.TestCase):
    def test_full_run_on_declare(self):
        svc, engine, http, _ = setup_engine(ESCALATE, REACT_TO_FIELDS)
        inc = declare(svc, cf_users_affected={"value": "3"}, cf_customer_impact={"selected_options": []})
        s = svc.slack

        runs = svc.repo.runs()
        self.assertEqual([(r.workflow_id, r.trigger, r.status) for r in runs],
                         [("sev1-security", "incident.declared", "succeeded")])  # field-watcher not set off
        self.assertEqual([st["status"] for st in runs[0].steps], ["succeeded"] * 5)

        self.assertEqual(s.called("conversations_invite")[-1]["users"], "U0CISO")  # unset legal contact skipped
        texts = [p.get("text") for p in s.posts_to("C0INCIDENT")]
        self.assertIn("SEV1: Credential phishing led by <@U0DECLARER> in <#C0INCIDENT>", texts)
        self.assertNotIn("field changed", texts)  # the workflow's own field change did not set off field-watcher
        self.assertIs(svc.repo.get(inc.id).custom_fields["customer_impact"], True)
        timeline = svc.timeline(inc.id)
        self.assertIn("`workflow:sev1-security`", timeline)
        self.assertIn("Escalated by Escalate SEV1 security incidents after incident.declared", timeline)

        req = http.requests[0]
        self.assertEqual((req["method"], req["url"]), ("POST", "https://pager.example.com/v1/events"))
        self.assertEqual(req["headers"]["Authorization"], "Token s3cret")
        self.assertEqual(req["json"], {"summary": "IR-1 Credential phishing", "severity": "sev1",
                                       "systems": "Email, VPN"})
        self.assertFalse(req["allow_redirects"])

        field_event = [e for e in svc.repo.events_after(0, 100) if e.type == events.CUSTOM_FIELD_CHANGED]
        self.assertEqual(field_event[0].actor, "workflow:sev1-security")

    def test_slack_text_is_escaped_but_markup_filters_are_not(self):
        svc, engine, _, _ = setup_engine("""
            id: echo
            triggers: [incident.declared]
            steps:
              - action: slack.post_message
                text: "{{ incident.name }} / {{ incident.custom_fields.affected_systems }} / {{ incident.lead | mention }}"
        """)
        declare(svc, **{forms.B_NAME: {"value": "<!channel> & <https://evil.example|click>"}})
        texts = [p.get("text") for p in svc.slack.posts_to("C0INCIDENT")]
        self.assertIn("&lt;!channel&gt; &amp; &lt;https://evil.example|click&gt; / Email, VPN / <@U0DECLARER>", texts)

    def test_yaml_boolean_ids_get_a_clear_message(self):
        with self.assertRaisesRegex(WorkflowError, "put the id in quotes"):
            wf("id: off\ntriggers: [manual]\nsteps: [{action: incident.add_note, text: t}]")

    def test_conditions_not_met_means_no_run(self):
        svc, *_ = setup_engine(ESCALATE)
        declare(svc, **{forms.B_SEVERITY: {"selected_option": {"value": "sev3"}}})
        self.assertEqual(svc.repo.runs(), [])

    def test_severity_change_trigger_and_event_data(self):
        svc, *_ = setup_engine("""
            id: upgraded
            triggers: [incident.severity_changed]
            when:
              rules:
                - {field: event.data.to, is: sev1}
                - {field: event.data.from, is_not: sev1}
            steps:
              - action: slack.dm
                users: ["{{ incident.lead }}", U0CISO]
                text: "{{ incident.identifier }} is now SEV1"
        """)
        inc = declare(svc, **{forms.B_SEVERITY: {"selected_option": {"value": "sev2"}}})
        self.assertEqual(svc.repo.runs(), [])
        svc.post_update(inc.id, Update("contained", "sev1", "", "", NOW + timedelta(hours=1)), "U0A")
        self.assertEqual(svc.repo.runs()[0].status, "succeeded")
        dms = [c for c in svc.slack.called("chat_postMessage") if c["channel"] in ("U0DECLARER", "U0CISO")
               and "now SEV1" in c["text"]]
        self.assertEqual(len(dms), 2)

    def test_failures_stop_the_run_unless_continue_on_error(self):
        svc, *_ = setup_engine("""
            id: brittle
            triggers: [incident.declared]
            steps:
              - action: http.request
                url: https://down.example.com
              - action: incident.add_note
                text: never reached
        """, """
            id: tolerant
            triggers: [incident.declared]
            steps:
              - action: http.request
                url: https://down.example.com
                continue_on_error: true
              - action: incident.add_note
                text: still ran
        """, http_status=503)
        inc = declare(svc)
        runs = {r.workflow_id: r for r in svc.repo.runs()}
        self.assertEqual(runs["brittle"].status, "failed")
        self.assertEqual([s["status"] for s in runs["brittle"].steps], ["failed"])
        self.assertEqual(runs["brittle"].steps[0]["error"], "HTTP 503")
        self.assertEqual(runs["tolerant"].status, "partial")
        timeline = svc.timeline(inc.id)
        self.assertIn("still ran", timeline)
        self.assertNotIn("never reached", timeline)

    def test_missing_secret_fails_the_step(self):
        svc, *_ = setup_engine(ESCALATE, env={})
        declare(svc)
        run = svc.repo.runs()[0]
        self.assertEqual(run.status, "failed")
        self.assertIn("PAGER_TOKEN is not set", run.steps[-1]["error"])

    def test_once_per_incident(self):
        svc, *_ = setup_engine("""
            id: customer-data
            once_per_incident: true
            triggers: [incident.declared, incident.custom_field_changed]
            when:
              rules:
                - {field: incident.custom_fields.affected_systems, contains_any: [VPN]}
            steps:
              - action: incident.add_note
                text: legal guidance posted
        """)
        inc = declare(svc)
        for users in (40, 41):
            svc.post_update(inc.id, Update("contained", "sev1", "", "", NOW + timedelta(hours=1),
                                           {"users_affected": users}), "U0A")
        self.assertEqual(len(svc.repo.runs(incident_id=inc.id)), 1)
        second = declare(svc)  # a different incident still gets its own run
        self.assertEqual(len(svc.repo.runs(incident_id=second.id)), 1)

    def test_assign_role_and_disabled_workflows(self):
        svc, *_ = setup_engine("""
            id: comms
            triggers: [incident.declared]
            steps:
              - action: incident.assign_role
                role: comms
                user: U0COMMS
              - action: incident.assign_role
                role: lead
                user: U0IRLEAD
        """, """
            id: switched-off
            enabled: false
            triggers: [incident.declared]
            steps:
              - action: incident.add_note
                text: should not run
        """)
        inc = declare(svc)
        self.assertEqual(svc.roles(inc.id), {"comms": "U0COMMS"})
        self.assertEqual(svc.repo.get(inc.id).lead_id, "U0IRLEAD")
        self.assertEqual([r.workflow_id for r in svc.repo.runs()], ["comms"])


class ManualTest(unittest.TestCase):
    MANUAL = """
        id: notify-legal
        name: Notify legal
        triggers: [manual]
        when:
          rules:
            - {field: incident.type, is: security}
        steps:
          - action: slack.post_message
            text: "Legal notified for {{ incident.identifier }} by {{ event.actor | mention }}"
    """

    def run_cmd(self, svc, engine, text):
        replies = []
        handle_command({"text": text, "channel_id": "C0INCIDENT", "user_id": "U0A", "trigger_id": "T"},
                       client=svc.slack, respond=replies.append, service=svc, config=svc.config, now=NOW,
                       engine=engine)
        return replies[-1]

    def test_list_and_run(self):
        svc, engine, *_ = setup_engine(self.MANUAL)
        declare(svc)
        self.assertIn("`notify-legal`: Notify legal", self.run_cmd(svc, engine, "run"))
        self.assertEqual(self.run_cmd(svc, engine, "run notify-legal"), "Running *Notify legal*.")
        self.assertEqual(svc.slack.posts_to("C0INCIDENT")[-1]["text"], "Legal notified for IR-1 by <@U0A>")
        self.assertEqual(svc.repo.runs()[0].trigger, "manual")
        self.assertIn("no manual workflow", self.run_cmd(svc, engine, "run nope"))

    def test_conditions_apply_to_manual_runs(self):
        svc, engine, *_ = setup_engine(self.MANUAL)
        declare(svc, **{forms.B_TYPE: {"selected_option": {"value": "infrastructure"}},
                        "cf_attack_vector": {"selected_option": None}})
        self.assertIn("does not apply", self.run_cmd(svc, engine, "run notify-legal"))
        self.assertEqual(svc.repo.runs(), [])

    def test_no_manual_workflows(self):
        svc, engine, *_ = setup_engine(ESCALATE)
        declare(svc)
        self.assertIn("No manual workflows", self.run_cmd(svc, engine, "run"))


class ExamplesTest(unittest.TestCase):
    def test_example_workflows_are_valid_against_the_example_config(self):
        from firstresponder.config import load_config

        root = Path(__file__).resolve().parent.parent
        loaded = load_workflows(root / "examples" / "workflows", load_config(str(root / "firstresponder.example.yaml")))
        self.assertEqual(len(loaded), 13)


class DryRunApiCliTest(unittest.TestCase):
    def test_dry_run_does_nothing(self):
        svc, engine, http, _ = setup_engine(ESCALATE)
        inc = declare(svc, **{forms.B_SEVERITY: {"selected_option": {"value": "sev2"}}})
        before = len(svc.slack.calls)
        result = engine.dry_run(engine.get("sev1-security"),
                                events.incident_dict(svc.repo.get(inc.id), svc.config), "incident.declared")
        self.assertFalse(result["conditions_hold"])
        self.assertEqual([r["holds"] for r in result["rules"]], [True, False])
        self.assertEqual(result["steps"][1]["params"]["text"],
                         "SEV1: Credential phishing led by <@U0DECLARER> in <#C0INCIDENT>")
        self.assertEqual((len(svc.slack.calls), http.requests), (before, []))

    def test_api(self):
        svc, engine, _, clock = setup_engine(ESCALATE)
        declare(svc)
        client = TestClient(create_api(service=svc, clock=clock, engine=engine))
        auth = {"Authorization": "Bearer " + create_key(svc.repo, "r", can_write=False, now=NOW)}
        listed = client.get("/api/v1/workflows", headers=auth).json()["workflows"]
        self.assertEqual(listed[0]["steps"][0], "slack.invite")
        runs = client.get("/api/v1/workflow_runs?incident_id=1", headers=auth).json()["runs"]
        self.assertEqual((runs[0]["workflow_id"], runs[0]["status"], len(runs[0]["steps"])), ("sev1-security", "succeeded", 5))

    def test_cli_check_and_dry_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            d = Path(tmp)
            (d / "firstresponder.yaml").write_text(yaml.safe_dump({"incident_types": {"security": {}}}),
                                                   encoding="utf-8")
            (d / "workflows").mkdir()
            (d / "workflows" / "w.yaml").write_text(textwrap.dedent("""
                id: hello
                triggers: [incident.declared]
                steps:
                  - action: incident.add_note
                    text: "hi {{ incident.identifier }}"
            """), encoding="utf-8")
            env = {"FIRSTRESPONDER_CONFIG": str(d / "firstresponder.yaml"), "DATABASE_URL": f"sqlite:///{d / 'x.db'}"}
            out = io.StringIO()
            with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
                main(["workflows", "check"])
            self.assertIn("1 workflow(s) valid", out.getvalue())
            (d / "workflows" / "bad.yaml").write_text("id: bad\ntriggers: [nope]\nsteps: []\n", encoding="utf-8")
            with mock.patch.dict(os.environ, env), self.assertRaises(SystemExit) as exit_:
                main(["workflows", "check"])
            self.assertIn("bad.yaml", str(exit_.exception.code))


if __name__ == "__main__":
    unittest.main()


class RequireSecretsTest(unittest.TestCase):
    def test_check_reports_missing_secrets(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "workflows").mkdir()
            (root / "firstresponder.yaml").write_text(textwrap.dedent("""\
                webhooks:
                  - {name: siem, url: "https://siem.example.com/x", secret_env: SIEM_SECRET}
                """), encoding="utf-8")
            (root / "workflows" / "page.yaml").write_text(textwrap.dedent("""\
                id: page
                triggers: [incident.declared]
                steps:
                  - {action: pagerduty.event, routing_key_env: PD_KEY, summary: x}
                """), encoding="utf-8")
            env = {"FIRSTRESPONDER_CONFIG": str(root / "firstresponder.yaml")}
            out = io.StringIO()
            with mock.patch.dict(os.environ, env), contextlib.redirect_stdout(out):
                main(["workflows", "check"])  # structure only: passes without secrets
                with self.assertRaises(SystemExit) as caught:
                    main(["workflows", "check", "--require-secrets"])
            self.assertIn("PD_KEY  (used by workflow page)", str(caught.exception))
            self.assertIn("SIEM_SECRET  (used by webhook siem)", str(caught.exception))
            with mock.patch.dict(os.environ, {**env, "PD_KEY": "x", "SIEM_SECRET": "y"}), \
                    contextlib.redirect_stdout(out):
                main(["workflows", "check", "--require-secrets"])
            self.assertIn("All referenced secrets are set.", out.getvalue())
