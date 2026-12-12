"""Phase 5: single sign-on, audit log, private incidents, alert intake,
PagerDuty and Jira actions, scheduled workflows and overdue updates."""

import base64
import json
import re
import tempfile
import textwrap
import unittest
from datetime import timedelta
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

from fastapi import FastAPI
from fastapi.testclient import TestClient

from firstresponder import events, forms
from firstresponder.alerts import AlertError, AlertIntake
from firstresponder.api import create_api
from firstresponder.apikeys import create_key
from firstresponder.audit import Audit
from firstresponder.config import ConfigError, load_config, parse_config
from firstresponder.db import Repository
from firstresponder.events import EventBus
from firstresponder.runtime import Runtime
from firstresponder.scheduler import Scheduler
from firstresponder.service import IncidentService
from firstresponder.settings_store import SettingsStore
from firstresponder.sso import OidcClient, SsoError
from firstresponder.web import auth, mount_web
from firstresponder.workflows import WorkflowEngine, WorkflowError, parse_workflow

from .fakes import NOW, FakeSlack, FakeZoom
from .test_service import CONFIG, Clock, declaration, make

ISSUER = "https://idp.example.com"


class Resp:
    def __init__(self, status=200, body=None):
        self.status_code = status
        self._body = body if body is not None else {}

    def json(self):
        return self._body


class FakeHttp:
    """Records requests; answers from a table of (method, url) -> Resp or callable(kwargs) -> Resp."""

    def __init__(self, routes=None):
        self.routes = routes or {}
        self.calls = []

    def _answer(self, method, url, kw):
        self.calls.append((method, url, kw))
        answer = self.routes.get((method, url), Resp(404))
        return answer(kw) if callable(answer) else answer

    def get(self, url, **kw):
        return self._answer("GET", url, kw)

    def post(self, url, **kw):
        return self._answer("POST", url, kw)


from cryptography.hazmat.primitives.asymmetric import rsa  # noqa: E402
import jwt as pyjwt  # noqa: E402

SIGNING_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)
OTHER_KEY = rsa.generate_private_key(public_exponent=65537, key_size=2048)


def jwk(private_key, kid: str) -> dict:
    key = json.loads(pyjwt.algorithms.RSAAlgorithm.to_jwk(private_key.public_key()))
    return {**key, "kid": kid, "use": "sig", "alg": "RS256"}


def id_token(claims: dict, key=SIGNING_KEY, kid: str = "k1", alg: str = "RS256") -> str:
    return pyjwt.encode(claims, key, algorithm=alg, headers={"kid": kid})


class FakeIdp(FakeHttp):
    """An OpenID Connect provider. self.claims are put in the next ID token (nonce filled in)."""

    def __init__(self, clock):
        super().__init__()
        self.clock = clock
        self.claims = {}
        self.nonce = None
        self.sign = lambda claims: id_token(claims)      # tests replace this to forge tokens
        self.routes[("GET", f"{ISSUER}/.well-known/openid-configuration")] = Resp(200, {
            "issuer": ISSUER, "authorization_endpoint": f"{ISSUER}/authorize", "token_endpoint": f"{ISSUER}/token",
            "userinfo_endpoint": f"{ISSUER}/userinfo", "jwks_uri": f"{ISSUER}/jwks",
            "id_token_signing_alg_values_supported": ["RS256"]})
        self.keys = [jwk(SIGNING_KEY, "k1")]
        self.routes[("GET", f"{ISSUER}/jwks")] = lambda kw: Resp(200, {"keys": list(self.keys)})
        self.routes[("POST", f"{ISSUER}/token")] = self._token

    def _token(self, kw):
        base = {"iss": ISSUER, "aud": "fr-client", "sub": "abc123", "email": "sam@example.com",
                "email_verified": True, "name": "Sam", "exp": self.clock().timestamp() + 300,
                "iat": self.clock().timestamp(), "nonce": self.nonce}
        base.update(self.claims)
        return Resp(200, {"access_token": "at", "id_token": self.sign({k: v for k, v in base.items() if v is not None})})


# ---- config ------------------------------------------------------------------------------------

class ConfigTest(unittest.TestCase):
    def test_sso(self):
        c = parse_config({"web": {"public_url": "https://fr.example.com",
                                  "sso": {"provider": "slack", "client_id": "123.456", "admins": ["Boss@Example.com"]}}})
        self.assertEqual((c.web.sso.issuer, c.web.sso.label, c.web.sso.admins),
                         ("https://slack.com", "Sign in with Slack", ("boss@example.com",)))
        bad = [
            {"sso": {"provider": "slack", "client_id": "x"}},                                     # no public_url
            {"public_url": "https://a.example.com", "sso": {"provider": "oidc", "client_id": "x"}},  # no issuer
            {"public_url": "https://a.example.com", "sso": {"issuer": "http://idp", "client_id": "x"}},
            {"public_url": "https://a.example.com", "sso": {"provider": "slack"}},                # no client id
            {"public_url": "https://a.example.com", "sso": {"provider": "slack", "client_id": "x",
                                                            "default_role": "root"}},
            {"password_login": False},                                                            # would lock out
        ]
        for web in bad:
            with self.assertRaises(ConfigError, msg=web):
                parse_config({"web": web})

    def test_audit_file_stays_next_to_the_config(self):
        self.assertEqual(parse_config({"audit": {"file": "logs/audit.jsonl"}}).audit.file, "logs/audit.jsonl")
        for bad in ("/etc/audit.jsonl", "..\\\\audit.jsonl", "../audit.log", "C:/audit.jsonl", "audit.txt",
                    "\\\\\\\\server\\\\share\\\\a.jsonl", "a/../../b.jsonl"):
            with self.assertRaises(ConfigError, msg=bad):
                parse_config({"audit": {"file": bad}})

    def test_alert_sources(self):
        c = parse_config({"alert_sources": [{"name": "Grafana", "lead": "U0LEAD12", "type": "security",
                                             "severity": "{{ 'sev1' if alert.critical else 'sev3' }}"}]})
        self.assertEqual(c.alert_source("grafana").type, "security")
        bad = [
            {"name": "x", "lead": "U0LEAD12", "type": "nope", "severity": "sev1"},
            {"name": "x", "lead": "U0LEAD12", "type": "security", "severity": "p0"},
            {"name": "x", "lead": "@alex", "type": "security", "severity": "sev1"},
            {"name": "x", "lead": "U0LEAD12", "type": "security", "severity": "{{ unclosed"},
            {"name": "x", "lead": "U0LEAD12", "type": "security"},
            {"lead": "U0LEAD12", "type": "security", "severity": "sev1"},
        ]
        for src in bad:
            with self.assertRaises(ConfigError, msg=src):
                parse_config({"alert_sources": [src]})


# ---- private incidents ------------------------------------------------------------------------------

def bus_service(extra=None, slack=None):
    raw = {**CONFIG, **(extra or {})}
    config = parse_config(raw)
    svc, clock = make(config=raw, slack=slack)
    svc.events = EventBus(svc.repo, config, webhook_routes=config.webhook_routes, clock=clock)
    received = []
    svc.events.subscribe(received.append)
    return svc, clock, received


class PrivateIncidentTest(unittest.TestCase):
    HOOKS = {"webhooks": [{"name": "siem", "url": "https://siem.example.com/x", "secret_env": "S1"},
                          {"name": "legal", "url": "https://legal.example.com/x", "secret_env": "S2",
                           "include_private": True}]}

    def test_private_incident_is_kept_quiet(self):
        svc, _, received = bus_service(self.HOOKS)
        inc = svc.declare(declaration(private=True), "U0D")
        s = svc.slack
        self.assertTrue(inc.is_private)
        self.assertEqual(s.posts_to("C0ANNOUNCE"), [])                        # no announcement
        self.assertEqual(inc.channel_name, "ir-2026-12-02-security-ir-1")     # named by ID, not by name
        self.assertIn(":lock: *Private*", str(s.posts_to("C0INCIDENT")[0]["blocks"]))
        self.assertTrue(received[-1]["incident"]["private"])
        routed = {d.webhook for d in svc.repo.deliveries()}
        self.assertEqual(routed, {"legal"})                                    # only the opted-in webhook
        svc.resolve(inc.id, "done", "U0D")
        self.assertEqual(s.posts_to("C0ANNOUNCE"), [])

    def test_type_can_force_private_and_form_has_the_box(self):
        raw = {**CONFIG, "incident_types": {"security": {}, "insider": {"private": True}}}
        svc, _ = make(config=raw)
        self.assertTrue(svc.declare(declaration(type_slug="insider"), "U0D").is_private)
        self.assertFalse(svc.declare(declaration(), "U0D").is_private)
        view = forms.build_declare(svc.config, type_slug="security", next_update_default=NOW + timedelta(hours=1))
        self.assertEqual(view["blocks"][-1]["block_id"], forms.B_PRIVATE)
        values = {
            forms.B_NAME: {"value": {"value": "x"}}, forms.B_TYPE: {"value": {"selected_option": {"value": "security"}}},
            forms.B_SEVERITY: {"value": {"selected_option": {"value": "sev1"}}},
            forms.B_UPDATE: {"value": {"selected_date_time": int((NOW + timedelta(hours=1)).timestamp())}},
            forms.B_PRIVATE: {"value": {"selected_options": [{"value": "private"}]}},
        }
        decl, errors = forms.parse_declare(values, svc.config, NOW)
        self.assertEqual(errors, {})
        self.assertTrue(decl.private)

    def test_api_hides_private_incidents_from_ordinary_keys(self):
        svc, clock, _ = bus_service()
        audit = Audit(svc.repo, clock=clock)
        client = TestClient(create_api(service=svc, clock=clock, audit=audit))
        plain = {"Authorization": "Bearer " + create_key(svc.repo, "plain", can_write=True, now=NOW)}
        trusted = {"Authorization": "Bearer " + create_key(svc.repo, "trusted", can_write=True, now=NOW,
                                                           can_read_private=True)}
        public = svc.declare(declaration(), "U0D")
        secret = svc.declare(declaration(private=True), "U0D")
        task = svc.add_task(secret.id, "Preserve evidence", "U0D")
        ids = [i["id"] for i in client.get("/api/v1/incidents", headers=plain).json()["incidents"]]
        self.assertEqual(ids, [public.id])
        for path in (f"/api/v1/incidents/{secret.id}", f"/api/v1/incidents/{secret.id}/timeline",
                     f"/api/v1/incidents/{secret.id}/tasks", f"/api/v1/incidents/{secret.id}/retrospective"):
            self.assertEqual(client.get(path, headers=plain).status_code, 404, path)
            self.assertEqual(client.get(path, headers=trusted).status_code, 200, path)
        self.assertEqual(client.post(f"/api/v1/incidents/{secret.id}/notes", json={"text": "x"},
                                     headers=plain).status_code, 404)
        self.assertEqual(client.patch(f"/api/v1/tasks/{task.id}", json={"done": True}, headers=plain).status_code, 404)
        self.assertEqual(client.get("/api/v1/tasks", headers=plain).json()["tasks"], [])
        evs = client.get("/api/v1/events", headers=plain).json()["events"]
        self.assertTrue(evs and all(not (e["incident"] or {}).get("private") for e in evs))
        self.assertTrue(any((e["incident"] or {}).get("private")
                            for e in client.get("/api/v1/events", headers=trusted).json()["events"]))
        r = client.post("/api/v1/incidents", headers=plain, json={
            "name": "Insider", "type": "security", "severity": "sev2", "lead": "U0LEAD",
            "next_update_at": (NOW + timedelta(hours=1)).isoformat(), "private": True})
        self.assertEqual(r.status_code, 201)
        self.assertTrue(svc.repo.get(r.json()["incident"]["id"]).is_private)
        # every API call is audited, including refused ones
        client.get("/api/v1/incidents", headers={"Authorization": "Bearer fr_nottherightkeyatall"})
        actions = {(e.actor, e.outcome) for e in svc.repo.audit()}
        self.assertIn(("api:plain", "ok"), actions)
        self.assertIn(("api:unknown", "denied"), actions)


# ---- alerts ---------------------------------------------------------------------------------------------

ALERTS = {"alert_sources": [{
    "name": "grafana", "lead": "U0ONCALL", "type": "security",
    "severity": "{% if alert.severity == 'critical' %}sev1{% else %}sev3{% endif %}",
    "title": "{{ alert.title }}", "summary": "{{ alert.message }}", "dedup_key": "{{ alert.fingerprint }}",
    "declare_when": "{{ alert.status == 'firing' }}", "resolve_when": "{{ alert.status == 'resolved' }}",
}, {"name": "siem", "lead": "U0ONCALL", "type": "security", "severity": "sev2", "dedup_key": "{{ alert.id }}",
    "resolve_when": "{{ alert.closed }}", "auto_resolve": True, "private": True}]}


class AlertTest(unittest.TestCase):
    def setUp(self):
        self.svc, self.clock, self.received = bus_service(ALERTS)
        self.client = TestClient(create_api(service=self.svc, clock=self.clock))
        self.key = {"Authorization": "Bearer " + create_key(self.svc.repo, "mon", can_write=True, now=NOW)}

    def send(self, source, body, headers=None):
        return self.client.post(f"/api/v1/alerts/{source}", json=body, headers=headers or self.key)

    def test_declare_group_resolve(self):
        alert = {"status": "firing", "severity": "critical", "fingerprint": "f1",
                 "title": "Impossible travel <!channel>", "message": "Login from two continents"}
        r = self.send("grafana", alert)
        self.assertEqual(r.status_code, 202, r.text)
        self.assertEqual(r.json()["action"], "declared")
        inc = self.svc.repo.get(1)
        self.assertEqual((inc.name, inc.severity_slug, inc.lead_id, inc.summary),
                         ("Impossible travel <!channel>", "sev1", "U0ONCALL", "Login from two continents"))
        card = self.svc.slack.posts_to("C0INCIDENT")[0]
        mrkdwn = [card["text"]] + [str(b) for b in card["blocks"] if b["type"] != "header"]  # headers are not parsed
        self.assertFalse(any("<!channel>" in m for m in mrkdwn))
        self.assertIn("&lt;!channel&gt;", card["text"])
        self.assertEqual(self.received[-1]["actor"], "alert:grafana")

        self.assertEqual(self.send("grafana", alert).json(), {"action": "grouped", "incident": "IR-1",
                                                               "detail": "added to the open incident"})
        self.assertEqual(len(self.svc.repo.list_incidents()), 1)
        self.assertEqual(self.send("grafana", {**alert, "fingerprint": "f2"}).json()["action"], "declared")
        r = self.send("grafana", {**alert, "status": "resolved"})
        self.assertEqual((r.json()["action"], r.json()["detail"]), ("resolved", "noted on the incident"))
        self.assertTrue(self.svc.repo.get(1).is_open)  # auto_resolve is off
        self.assertIn("reports the alert is resolved", self.svc.timeline(1))
        self.assertEqual(self.send("grafana", {**alert, "status": "pending"}).json()["action"], "ignored")
        self.assertEqual([a.action for a in self.svc.repo.alerts(source="grafana")][::-1],
                         ["declared", "grouped", "declared", "resolved", "ignored"])

    def test_auto_resolve_and_private(self):
        self.send("siem", {"id": "case-7", "closed": False})
        inc = self.svc.repo.get(1)
        self.assertTrue(inc.is_private)
        self.assertEqual(self.send("siem", {"id": "case-7", "closed": True}).json()["detail"], "incident resolved")
        self.assertFalse(self.svc.repo.get(1).is_open)
        self.assertEqual(self.send("siem", {"id": "case-7", "closed": True}).json()["action"], "ignored")

    def test_refusals(self):
        self.assertEqual(self.send("nope", {}).status_code, 404)
        read = {"Authorization": "Bearer " + create_key(self.svc.repo, "ro", can_write=False, now=NOW)}
        self.assertEqual(self.send("grafana", {"status": "firing"}, read).status_code, 403)
        r = self.client.post("/api/v1/alerts/grafana", content=b"not json", headers=self.key)
        self.assertEqual(r.status_code, 422)
        self.assertEqual(self.client.post("/api/v1/alerts/grafana", content=b"[1]", headers=self.key).status_code, 422)
        self.assertEqual(self.client.post("/api/v1/alerts/grafana", content=b"x" * (300 * 1024),
                                          headers=self.key).status_code, 413)
        # the alert decides the severity through the template; a value outside the list is refused
        svc, clock, _ = bus_service({"alert_sources": [{"name": "x", "lead": "U0ONCALL", "type": "security",
                                                        "severity": "{{ alert.sev }}"}]})
        with self.assertRaises(AlertError):
            AlertIntake(svc, clock).receive("x", {"sev": "p0"})
        self.assertEqual(svc.repo.alerts()[0].action, "failed")
        self.assertEqual(svc.repo.list_incidents(), [])

    def test_templates_are_sandboxed(self):
        svc, clock, _ = bus_service({"alert_sources": [{
            "name": "x", "lead": "U0ONCALL", "type": "security", "severity": "sev1",
            "title": "{{ alert.__class__.__mro__ }}"}]})
        with self.assertRaises(AlertError):
            AlertIntake(svc, clock).receive("x", {})


# ---- scheduler and workflow actions ---------------------------------------------------------------------------

class SchedulerTest(unittest.TestCase):
    def setUp(self):
        self.svc, self.clock, self.received = bus_service({"update_overdue_minutes": 5})
        self.inc = self.svc.declare(declaration(), "U0LEAD")  # next update due NOW + 1h

    def test_overdue_fires_once_per_missed_update(self):
        sched = Scheduler(self.svc, None, clock=self.clock)
        self.clock.now = NOW + timedelta(minutes=64)
        self.assertEqual(sched.tick()["overdue"], [])
        self.clock.now = NOW + timedelta(minutes=66)
        self.assertEqual(sched.tick()["overdue"], [self.inc.id])
        self.assertEqual(sched.tick()["overdue"], [])  # only once
        self.assertEqual(self.received[-1]["type"], events.UPDATE_OVERDUE)
        self.assertIn("is overdue", self.svc.slack.posts_to("C0INCIDENT")[-1]["text"])
        from firstresponder.forms import Update

        self.svc.post_update(self.inc.id, Update("investigating", "sev1", "a", "b", NOW + timedelta(hours=2)), "U0LEAD")
        self.clock.now = NOW + timedelta(hours=2, minutes=6)
        self.assertEqual(sched.tick()["overdue"], [self.inc.id])  # the next missed update counts again

    def test_scheduled_workflows(self):
        every = parse_workflow({"id": "every", "triggers": ["schedule"], "schedule": {"every_minutes": 30},
                                "when": [{"field": "incident.severity", "is": "sev1"}],
                                "steps": [{"action": "slack.post_message", "text": "still open"}]}, self.svc.config)
        after = parse_workflow({"id": "quiet", "triggers": ["schedule"],
                                "schedule": {"after_minutes": 45, "since": "last_update"},
                                "steps": [{"action": "incident.add_note", "text": "no update for 45m"}]},
                               self.svc.config)
        engine = WorkflowEngine(workflows=[every, after], service=self.svc, session=object(),
                                submit=lambda fn, *a: fn(*a), clock=self.clock)
        sched = Scheduler(self.svc, engine, clock=self.clock)
        times = {}
        for minute in range(0, 121, 5):
            self.clock.now = NOW + timedelta(minutes=minute)
            for wf_id, _ in sched.tick()["runs"]:
                times.setdefault(wf_id, []).append(minute)
        self.assertEqual(times["every"], [30, 60, 90, 120])
        self.assertEqual(times["quiet"], [45])  # once, until an update re-arms it
        from firstresponder.forms import Update

        self.svc.post_update(self.inc.id, Update("investigating", "sev2", "a", "b", NOW + timedelta(hours=5)), "U0LEAD")
        for minute in range(125, 200, 5):
            self.clock.now = NOW + timedelta(minutes=minute)
            for wf_id, _ in sched.tick()["runs"]:
                times.setdefault(wf_id, []).append(minute)
        self.assertEqual(times["every"], [30, 60, 90, 120])  # sev2 now: its condition no longer holds
        self.assertEqual(times["quiet"], [45, 165])           # 45 minutes after the update at 120
        self.svc.resolve(self.inc.id, "done", "U0LEAD")
        self.clock.now = NOW + timedelta(hours=10)
        self.assertEqual(sched.tick()["runs"], [])            # nothing for resolved incidents

    def test_schedule_validation(self):
        for raw in ({"triggers": ["schedule"]}, {"triggers": ["schedule"], "schedule": {"every_minutes": 1}},
                    {"triggers": ["schedule"], "schedule": {"every_minutes": 30, "after_minutes": 30}},
                    {"triggers": ["schedule"], "schedule": {"after_minutes": 30, "since": "lunch"}},
                    {"triggers": ["manual"], "schedule": {"every_minutes": 30}}):
            with self.assertRaises(WorkflowError, msg=raw):
                parse_workflow({"id": "x", "steps": [{"action": "incident.add_note", "text": "x"}], **raw},
                               self.svc.config)


class IntegrationActionTest(unittest.TestCase):
    def run_wf(self, step, http, env, svc=None):
        svc = svc or make()[0]
        inc = svc.declare(declaration(), "U0LEAD") if not svc.repo.list_incidents() else svc.repo.get(1)
        wf = parse_workflow({"id": "x", "triggers": ["manual"], "steps": [step]}, svc.config)
        engine = WorkflowEngine(workflows=[wf], service=svc, session=http, submit=lambda fn, *a: fn(*a), env=env)
        engine.run_manual("x", inc.id, "U0LEAD")
        return svc, svc.repo.runs(workflow_id="x")[0]

    def test_pagerduty(self):
        http = FakeHttp({("POST", "https://events.pagerduty.com/v2/enqueue"): Resp(202, {"status": "success"})})
        _, run = self.run_wf({"action": "pagerduty.event", "routing_key_env": "PD_KEY",
                              "summary": "{{ incident.identifier }}: {{ incident.name }}",
                              "severity": "{{ 'critical' if incident.severity.slug == 'sev1' else 'warning' }}"},
                             http, {"PD_KEY": "rk-123"})
        self.assertEqual(run.status, "succeeded", run.steps)
        body = http.calls[0][2]["json"]
        self.assertEqual((body["routing_key"], body["event_action"], body["dedup_key"], body["payload"]["severity"]),
                         ("rk-123", "trigger", "IR-1", "critical"))
        self.assertEqual(body["payload"]["summary"], "IR-1: Phishing of finance team")
        _, run = self.run_wf({"action": "pagerduty.event", "routing_key_env": "PD_KEY", "summary": "x"},
                             FakeHttp(), {})
        self.assertIn("PD_KEY is not set", run.steps[0]["error"])
        with self.assertRaises(WorkflowError):
            parse_workflow({"id": "x", "triggers": ["manual"], "steps": [
                {"action": "pagerduty.event", "routing_key_env": "PD_KEY"}]}, make()[0].config)

    def test_jira(self):
        url = "https://acme.atlassian.net/rest/api/3/issue"
        http = FakeHttp({("POST", url): Resp(201, {"key": "SEC-42"})})
        raw = {**CONFIG, "custom_fields": [{"slug": "ticket", "name": "Ticket", "type": "text"}]}
        svc, run = self.run_wf({"action": "jira.create_issue", "base_url": "https://acme.atlassian.net",
                                "project": "SEC", "summary": "{{ incident.identifier }} follow-up",
                                "description": "Line one\nLine two", "email_env": "JIRA_EMAIL",
                                "token_env": "JIRA_TOKEN", "save_to_field": "ticket", "labels": ["incident"]},
                               http, {"JIRA_EMAIL": "bot@example.com", "JIRA_TOKEN": "t0k"}, make(config=raw)[0])
        self.assertEqual(run.status, "succeeded", run.steps)
        kw = http.calls[0][2]
        self.assertEqual(kw["headers"]["Authorization"], "Basic " + base64.b64encode(b"bot@example.com:t0k").decode())
        self.assertEqual(kw["json"]["fields"]["summary"], "IR-1 follow-up")
        self.assertEqual(len(kw["json"]["fields"]["description"]["content"]), 2)
        self.assertIn("SEC-42", svc.slack.posts_to("C0INCIDENT")[-1]["text"])
        self.assertEqual(svc.repo.get(1).custom_fields["ticket"], "SEC-42")
        self.assertEqual(svc.slack.called("bookmarks_add")[-1]["link"], "https://acme.atlassian.net/browse/SEC-42")
        for bad in ({"base_url": "http://acme.atlassian.net"}, {"project": "sec"}, {"save_to_field": "nope"}):
            step = {"action": "jira.create_issue", "base_url": "https://acme.atlassian.net", "project": "SEC",
                    "summary": "x", "email_env": "E", "token_env": "T", **bad}
            with self.assertRaises(WorkflowError, msg=bad):
                parse_workflow({"id": "x", "triggers": ["manual"], "steps": [step]}, make(config=raw)[0].config)


# ---- single sign-on -----------------------------------------------------------------------------------------

class OidcUnitTest(unittest.TestCase):
    def setUp(self):
        self.clock = Clock()
        self.idp = FakeIdp(self.clock)
        settings = parse_config({"web": {"public_url": "https://fr.example.com", "sso": {
            "issuer": ISSUER, "client_id": "fr-client", "allowed_domains": ["example.com"]}}}).web.sso
        self.client = OidcClient(settings, client_secret="s3cret", redirect_uri="https://fr.example.com/auth/callback",
                                 session=self.idp, clock=lambda: self.clock().timestamp())

    def begin(self):
        url, state = self.client.start("/incidents/1")
        q = parse_qs(urlsplit(url).query)
        self.idp.nonce = q["nonce"][0]
        return q, state

    def test_happy_path(self):
        q, state = self.begin()
        self.assertEqual((q["response_type"], q["code_challenge_method"], q["client_id"]),
                         (["code"], ["S256"], ["fr-client"]))
        identity, target = self.client.finish(code="c", state=state, cookie_state=state)
        self.assertEqual((identity.email, identity.subject, target), ("sam@example.com", f"{ISSUER}|abc123",
                                                                      "/incidents/1"))
        sent = [c for c in self.idp.calls if c[0] == "POST"][-1][2]["data"]
        self.assertEqual((sent["client_secret"], sent["grant_type"]), ("s3cret", "authorization_code"))
        self.assertTrue(sent["code_verifier"])
        with self.assertRaises(SsoError):  # a state is used once
            self.client.finish(code="c", state=state, cookie_state=state)

    def refused(self, message: str):
        _, state = self.begin()
        with self.assertRaisesRegex(SsoError, message):
            self.client.finish(code="c", state=state, cookie_state=state)

    def test_signatures_are_verified_with_the_published_keys(self):
        forged = {
            "signature's not valid|signature is not valid": lambda c: id_token(c, key=OTHER_KEY),   # right kid, wrong key
            "does not publish": lambda c: id_token(c, kid="k9"),                                    # unknown key
            "algorithm FirstResponder accepts": lambda c: pyjwt.encode(c, None, algorithm="none"),  # unsigned
            "algorithm FirstResponder accepts ": lambda c: pyjwt.encode(c, "s3cret" * 6, algorithm="HS256"),
            "unreadable": lambda c: "not.a-token",
        }
        for message, sign in forged.items():
            with self.subTest(message):
                self.idp.sign = sign
                self.refused(message.strip())

    def test_key_rotation_refetches_the_keys_once(self):
        _, state = self.begin()
        self.client.finish(code="c", state=state, cookie_state=state)      # caches k1
        self.idp.keys = [jwk(OTHER_KEY, "k2")]                              # the provider rotates
        self.idp.sign = lambda c: id_token(c, key=OTHER_KEY, kid="k2")
        _, state = self.begin()
        identity, _ = self.client.finish(code="c", state=state, cookie_state=state)
        self.assertEqual(identity.email, "sam@example.com")
        fetches = [c for c in self.idp.calls if c[1].endswith("/jwks")]
        self.idp.sign = lambda c: id_token(c, kid="k3")                     # unknown again: no new fetch yet
        self.refused("does not publish")
        self.assertEqual(len([c for c in self.idp.calls if c[1].endswith("/jwks")]), len(fetches))

    def test_not_before_and_missing_keys(self):
        self.idp.claims = {"nbf": NOW.timestamp() + 600}
        self.refused("not valid yet")
        self.idp.claims = {}
        meta = self.idp.routes[("GET", f"{ISSUER}/.well-known/openid-configuration")]._body
        meta.pop("jwks_uri")
        self.client._metadata = None
        with self.assertRaisesRegex(SsoError, "publishes no signing keys"):
            self.client.start("/")

    def test_everything_that_must_be_refused(self):
        cases = [
            ({"aud": "someone-else"}, None), ({"iss": "https://evil.example.com"}, None),
            ({"exp": NOW.timestamp() - 600}, None), ({"nonce": "replayed"}, None),
            ({"email_verified": False}, None), ({"email": "sam@evil.example"}, None),
            ({}, "other-browser-state"),
        ]
        for claims, cookie in cases:
            _, state = self.begin()
            self.idp.claims = claims
            with self.assertRaises(SsoError, msg=(claims, cookie)):
                self.client.finish(code="c", state=state, cookie_state=cookie or state)
        _, state = self.begin()
        self.clock.now = NOW + timedelta(minutes=11)  # too slow
        with self.assertRaises(SsoError):
            self.client.finish(code="c", state=state, cookie_state=state)


class WebEnterpriseTest(unittest.TestCase):
    PASSWORD = "correct horse battery"

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        root = Path(self.tmp.name)
        self.path = root / "firstresponder.yaml"
        self.path.write_text(textwrap.dedent(f"""\
            channel: {{timezone: UTC}}
            web:
              enabled: true
              public_url: https://fr.example.com
              sso:
                issuer: {ISSUER}
                client_id: fr-client
                default_role: responder
                admins: [boss@example.com]
            audit: {{file: audit.jsonl}}
            alert_sources:
              - {{name: grafana, lead: U0ONCALL, type: security, severity: sev2}}
            """), encoding="utf-8")
        config = load_config(str(self.path))
        self.clock = Clock()
        self.svc = IncidentService(config=config, repo=Repository(), slack=FakeSlack(), bot_user_id="U0BOT",
                                   zoom=FakeZoom(), clock=self.clock)
        self.audit = Audit(self.svc.repo, file=root / "audit.jsonl", clock=self.clock)
        self.runtime = Runtime(config_path=self.path, service=self.svc, env={"SSO_CLIENT_SECRET": "s3cret"},
                               audit=self.audit)
        self.idp = FakeIdp(self.clock)
        app = FastAPI()
        create_api(service=self.svc, clock=self.clock, app=app, audit=self.audit)
        mount_web(app, runtime=self.runtime, store=SettingsStore(self.runtime, clock=self.clock), clock=self.clock,
                  audit=self.audit, sso_session=self.idp)
        self.client = TestClient(app, base_url="https://fr.example.com", follow_redirects=False)
        auth.create_user(self.svc.repo, "admin", self.PASSWORD, "admin", now=NOW)
        self.public = self.svc.declare(declaration(), "U0LEAD")
        self.secret = self.svc.declare(declaration(name="Insider case", private=True), "U0LEAD")

    def tearDown(self):
        self.tmp.cleanup()

    def sso_login(self, **claims):
        self.client.cookies.clear()
        r = self.client.get("/login/sso?next=/incidents")
        self.assertEqual(r.status_code, 303, r.text[:300])
        q = parse_qs(urlsplit(r.headers["location"]).query)
        self.assertEqual(q["redirect_uri"], ["https://fr.example.com/auth/callback"])
        self.idp.nonce, self.idp.claims = q["nonce"][0], claims
        return self.client.get(f"/auth/callback?code=c&state={q['state'][0]}")

    def test_sign_in_with_sso_creates_the_account(self):
        self.assertIn("Sign in with SSO", self.client.get("/login").text)
        r = self.sso_login(**{"https://slack.com/user_id": "U0SAM"})
        self.assertEqual((r.status_code, r.headers["location"]), (303, "/incidents"))
        user = self.svc.repo.user_by_name("sam")
        self.assertEqual((user.role, user.email, user.slack_user_id), ("responder", "sam@example.com", "U0SAM"))
        self.assertEqual(self.client.get("/incidents").status_code, 200)
        # a second sign-in finds the same account
        self.sso_login(**{"https://slack.com/user_id": "U0SAM"})
        self.assertEqual(len([u for u in self.svc.repo.users() if u.email == "sam@example.com"]), 1)
        # actions show up in Slack as the person, not as a web account
        csrf = re.search(r'name="csrf" value="([^"]+)"', self.client.get("/").text).group(1)
        self.client.post(f"/incidents/{self.public.id}/tasks", data={"title": "Block domain", "csrf": csrf})
        self.assertEqual(self.svc.repo.tasks(self.public.id)[0].created_by, "U0SAM")

    def test_sso_admins_and_refusals(self):
        self.sso_login(email="boss@example.com", sub="boss")
        self.assertEqual(self.svc.repo.user_by_name("boss").role, "admin")
        r = self.sso_login(email_verified=False, sub="x2")
        self.assertEqual(r.status_code, 401)
        self.assertIn("not verified", r.text)
        boss = self.svc.repo.user_by_name("boss")
        self.svc.repo.update_user(boss.id, disabled=True)
        self.assertEqual(self.sso_login(email="boss@example.com", sub="boss").status_code, 401)
        r = self.client.get("/auth/callback?code=c&state=forged")
        self.assertEqual(r.status_code, 401)
        failed = [e for e in self.svc.repo.audit(action="login.sso") if e.outcome == "failed"]
        self.assertEqual(len(failed), 3)

    def test_private_incidents_in_the_web_ui(self):
        self.sso_login(**{"https://slack.com/user_id": "U0SAM"})
        self.assertNotIn("Insider case", self.client.get("/incidents").text)
        self.assertEqual(self.client.get(f"/incidents/{self.secret.id}").status_code, 404)
        self.svc.assign_roles(self.secret.id, {"lead": "U0LEAD", "comms": "U0SAM"}, "U0LEAD")  # now involved
        self.assertIn("Insider case", self.client.get("/incidents").text)
        self.assertEqual(self.client.get(f"/incidents/{self.secret.id}").status_code, 200)
        self.login_admin()
        self.assertIn("Insider case", self.client.get("/incidents").text)

    def login_admin(self):
        self.client.cookies.clear()
        r = self.client.post("/login", data={"username": "admin", "password": self.PASSWORD})
        self.assertEqual(r.status_code, 303)

    def test_audit_log_page_csv_and_file(self):
        self.client.post("/login", data={"username": "admin", "password": "wrong password!!"})
        self.login_admin()
        self.client.get(f"/incidents/{self.public.id}")
        self.client.get(f"/incidents/{self.public.id}/retro.md")
        csrf = re.search(r'name="csrf" value="([^"]+)"', self.client.get("/").text).group(1)
        self.client.post("/settings/apikeys", data={"name": "=cmd", "csrf": csrf})  # refused name, still audited
        page = self.client.get("/settings/audit").text
        for action in ("login.password", "incident.view", "incident.export", "web.post"):
            self.assertIn(action, page)
        self.assertIn("failed", page)
        csv_text = self.client.get("/settings/audit.csv").text
        self.assertIn("incident.view", csv_text)
        self.assertNotIn(",=", csv_text)  # nothing can start a spreadsheet formula
        lines = (Path(self.tmp.name) / "audit.jsonl").read_text(encoding="utf-8").splitlines()
        self.assertTrue(any(json.loads(line)["action"] == "incident.view" for line in lines))
        self.assertNotIn(self.PASSWORD, "\n".join(lines))
        self.assertEqual(self.client.get("/settings/audit?action=login").status_code, 200)

    def test_settings_pages(self):
        self.login_admin()
        for path in ("/settings/alerts", "/settings/audit", "/settings/users", "/settings/general",
                     "/settings/alerts?edit=grafana"):
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200, path)
        self.assertIn("/api/v1/alerts/grafana", self.client.get("/settings/alerts").text)
        csrf = re.search(r'name="csrf" value="([^"]+)"', self.client.get("/").text).group(1)
        r = self.client.post("/settings/alerts", data={"csrf": csrf, "name": "datadog", "lead": "U0ONCALL",
                                                        "type": "security", "severity": "sev1",
                                                        "title": "{{ alert.title }}", "auto_resolve": "on"})
        self.assertEqual(r.status_code, 303)
        self.assertTrue(self.svc.config.alert_source("datadog").auto_resolve)
        r = self.client.post("/settings/sso", data={"csrf": csrf, "provider": "slack", "client_id": "1.2",
                                                     "client_secret_env": "SLACK_SSO_SECRET", "default_role": "viewer"})
        self.assertEqual(r.status_code, 303)
        self.assertEqual((self.svc.config.web.sso.issuer, self.svc.config.web.password_login),
                         ("https://slack.com", False))
        self.client.cookies.clear()
        r = self.client.post("/login", data={"username": "admin", "password": self.PASSWORD})
        self.assertIn("Password sign-in is turned off", r.text)


if __name__ == "__main__":
    unittest.main()
