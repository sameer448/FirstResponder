"""Metrics, runbooks, and the Opsgenie and Linear workflow actions."""

import copy
import re
import unittest
from datetime import timedelta
from types import SimpleNamespace

from fastapi import FastAPI
from fastapi.testclient import TestClient

from firstresponder import metrics
from firstresponder.api import create_api
from firstresponder.apikeys import create_key
from firstresponder.commands import handle_command
from firstresponder.config import ConfigError, parse_config
from firstresponder.forms import Update
from firstresponder.runbooks import RunbookFlow
from firstresponder.runtime import Runtime
from firstresponder.service import IncidentError
from firstresponder.settings_store import SettingsStore
from firstresponder.web import auth, mount_web
from firstresponder.workflows import WorkflowEngine, WorkflowError, parse_workflow

from .fakes import NOW
from .test_enterprise import FakeHttp, Resp
from .test_service import CONFIG, declaration, make

RUNBOOKS = [
    {"id": "security-first-hour", "title": "Security: first hour", "url": "https://wiki.example.com/rb/security",
     "when": {"incident_types": ["security"]}, "auto_attach": True,
     "sections": [
         {"title": "Contain", "steps": [{"title": "Block the sender domain", "assignee": "lead", "due_in_minutes": 30},
                                        {"title": "Purge the lure from mailboxes", "assignee": "role:comms"}]},
         {"title": "Recover", "steps": ["Reset passwords of people who clicked"]}]},
    {"id": "sev1-exec-brief", "title": "SEV1 executive briefing", "when": {"severities": ["sev1"]},
     "auto_attach": True, "steps": ["Brief the CISO", "Schedule a 2-hourly exec update"]},
    {"id": "ransomware", "title": "Ransomware", "when": {"incident_types": ["security"]},
     "steps": ["Isolate affected hosts", "Preserve evidence"]},
]
CONFIG_RB = {**CONFIG, "roles": [{"slug": "comms", "name": "Communications Lead"}], "runbooks": RUNBOOKS}


class Recorder:
    def __init__(self):
        self.events = []

    def publish(self, event_type, inc, actor, data=None):
        self.events.append((event_type, inc.id, actor, data or {}))


def runbook_service(config=None):
    svc, clock = make(config=config or CONFIG_RB)
    svc.runbooks = RunbookFlow(svc)
    svc.events = Recorder()
    return svc, clock


# ---- metrics ------------------------------------------------------------------------------------------

def inc(i, created, resolved=None, type_slug="security", sev="sev1", private=False):
    return SimpleNamespace(id=i, created_at=created, resolved_at=resolved, type_slug=type_slug, severity_slug=sev,
                           status_slug="resolved" if resolved else "investigating", is_private=private,
                           is_open=resolved is None)


def task(i, incident_id, created, done=None, due=None, runbook=None):
    return SimpleNamespace(id=i, incident_id=incident_id, created_at=created, done_at=done, due_at=due,
                           runbook=runbook, section=None)


class MetricsMathTest(unittest.TestCase):
    def test_median_and_percentile(self):
        self.assertIsNone(metrics.median([]))
        self.assertEqual(metrics.median([3, 1, 2]), 2)
        self.assertEqual(metrics.median([1, 2, 3, 10]), 2.5)
        self.assertEqual(metrics.percentile(list(range(1, 11)), 90), 9)
        self.assertEqual(metrics.percentile([5], 90), 5)
        self.assertIsNone(metrics.percentile([], 90))

    def setUp(self):
        self.config = parse_config(CONFIG_RB)
        h = timedelta(hours=1)
        self.incidents = [
            inc(1, NOW - timedelta(days=10), NOW - timedelta(days=10) + 2 * h),                  # 2h
            inc(2, NOW - timedelta(days=20), NOW - timedelta(days=20) + 4 * h, sev="sev2"),      # 4h
            inc(3, NOW - timedelta(days=40), NOW - timedelta(days=40) + 30 * h, type_slug="infrastructure"),  # 30h
            inc(4, NOW - timedelta(days=2)),                                                     # open
            inc(5, NOW - timedelta(days=120), NOW - timedelta(days=119)),                         # previous period
        ]
        self.tasks = [task(1, 1, NOW - timedelta(days=10), done=NOW - timedelta(days=9)),
                      task(2, 1, NOW - timedelta(days=10), due=NOW - h, runbook="security-first-hour"),
                      task(3, 4, NOW - timedelta(days=2), done=NOW - timedelta(days=2) + h, runbook="security-first-hour"),
                      task(4, 5, NOW - timedelta(days=120))]
        self.retros = [SimpleNamespace(incident_id=1, status="complete", closed_at=NOW - timedelta(days=8)),
                       SimpleNamespace(incident_id=2, status="skipped", closed_at=None)]
        self.data = metrics.Inputs(incidents=self.incidents, tasks=self.tasks, retros=self.retros,
                                   first_update={1: NOW - timedelta(days=10) + timedelta(minutes=20),
                                                 4: NOW - timedelta(days=2) + timedelta(minutes=40)},
                                   overdue={4})

    def test_headline(self):
        r = metrics.compute(self.data, now=NOW, days=90, config=self.config)
        h = r["headline"]
        self.assertEqual((h["declared"], h["declared_previous"], h["resolved"], h["open_now"]), (4, 1, 3, 1))
        self.assertEqual(h["ttr_median"], 4 * 3600)
        self.assertEqual(h["ttr_p90"], 30 * 3600)
        self.assertEqual(h["ttfu_median"], 30 * 60)
        self.assertEqual(h["update_overdue_rate"], 25)
        self.assertEqual((h["tasks"], h["tasks_done_rate"], h["tasks_open"], h["tasks_overdue"]), (3, 67, 1, 1))
        self.assertEqual(h["retro_rate"], 33)              # 1 complete of 3 resolved
        self.assertEqual(h["retros_skipped"], 1)
        self.assertEqual(h["retro_lag_median"], timedelta(days=2, hours=-2).total_seconds())
        self.assertEqual(r["unit"], "week")

    def test_breakdowns_runbooks_and_filters(self):
        r = metrics.compute(self.data, now=NOW, days=90, config=self.config)
        sev1 = next(x for x in r["by_severity"] if x["slug"] == "sev1")
        self.assertEqual((sev1["count"], sev1["ttr_median"]), (3, 16 * 3600))
        self.assertEqual([t["slug"] for t in r["by_type"]], ["security", "infrastructure"])
        rb = r["runbooks"][0]
        self.assertEqual((rb["id"], rb["title"], rb["incidents"], rb["steps"], rb["done_rate"], rb["overdue"]),
                         ("security-first-hour", "Security: first hour", 2, 2, 50, 1))
        only = metrics.compute(self.data, now=NOW, days=90, config=self.config, type_slug="infrastructure")
        self.assertEqual(only["headline"]["declared"], 1)
        self.assertEqual(sum(p["count"] for p in r["series"]), 4)

    def test_monthly_buckets_for_long_periods(self):
        r = metrics.compute(self.data, now=NOW, days=365, config=self.config)
        self.assertEqual(r["unit"], "month")
        self.assertEqual(sum(p["count"] for p in r["series"]), 5)
        self.assertLessEqual(len(r["series"]), 13)

    def test_csv_rows(self):
        rows = list(metrics.incident_rows(self.data, now=NOW, days=30, config=self.config))
        self.assertEqual([r["incident"] for r in rows], ["IR-2", "IR-1", "IR-4"])
        first = rows[1]
        self.assertEqual((first["time_to_resolve_minutes"], first["time_to_first_update_minutes"],
                          first["tasks"], first["tasks_done"], first["runbooks"], first["retrospective"]),
                         (120, 20, 2, 1, "security-first-hour", "complete"))


# ---- runbook settings -----------------------------------------------------------------------------------

class RunbookConfigTest(unittest.TestCase):
    def test_parsed(self):
        cfg = parse_config(CONFIG_RB)
        rb = cfg.runbook("security-first-hour")
        self.assertEqual([s.section for s in rb.steps], ["Contain", "Contain", "Recover"])
        self.assertEqual((rb.steps[0].assignee, rb.steps[0].due_in_minutes), ("lead", 30))
        self.assertTrue(rb.auto_attach)

    def test_bad_runbooks(self):
        def with_rb(**changes):
            data = copy.deepcopy(CONFIG_RB)
            data["runbooks"] = [{"id": "x", "title": "X", "steps": ["a"], **changes}]
            return data

        for bad in ({"id": "Bad Id"}, {"url": "http://wiki"}, {"sections": []},
                    {"steps": [{"title": "a", "assignee": "role:nope"}]},
                    {"steps": [{"title": "a", "assignee": "U0123"}]},
                    {"steps": [{"title": "a", "due_in_minutes": 0}]},
                    {"auto_attach": True}, {"when": {"incident_types": ["nope"]}},
                    {"steps": []}, {"unknown": 1}):
            with self.assertRaises(ConfigError, msg=bad):
                parse_config(with_rb(**bad))
        data = copy.deepcopy(CONFIG_RB)
        data["runbooks"] = RUNBOOKS + [RUNBOOKS[0]]
        with self.assertRaises(ConfigError):
            parse_config(data)


# ---- runbooks on incidents ------------------------------------------------------------------------------------

class RunbookFlowTest(unittest.TestCase):
    def test_auto_attached_on_declare(self):
        svc, _ = runbook_service()
        inc = svc.declare(declaration(), "U0LEAD")
        self.assertEqual(svc.repo.runbooks_attached(inc.id), ["security-first-hour", "sev1-exec-brief"])
        steps = [t for t in svc.repo.tasks(inc.id) if t.runbook == "security-first-hour"]
        self.assertEqual([(t.title, t.section) for t in steps],
                         [("Block the sender domain", "Contain"), ("Purge the lure from mailboxes", "Contain"),
                          ("Reset passwords of people who clicked", "Recover")])
        self.assertEqual(steps[0].assignee, svc.repo.get(inc.id).lead_id)
        self.assertEqual(steps[0].due_at, NOW + timedelta(minutes=30))
        self.assertIsNone(steps[1].assignee)                   # nobody holds the comms role yet
        post = next(p for p in svc.slack.posts_to("C0INCIDENT") if "Runbook attached" in p["text"])
        flat = str(post["blocks"])
        self.assertIn("Security: first hour", flat)
        self.assertIn("Contain", flat)
        self.assertIn("Nobody holds the Communications Lead role yet", flat)
        self.assertIn("https://wiki.example.com/rb/security",
                      [b["link"] for b in svc.slack.called("bookmarks_add")])
        attached = [e for e in svc.events.events if e[0] == "runbook.attached"]
        self.assertEqual([e[3]["runbook"] for e in attached], ["security-first-hour", "sev1-exec-brief"])
        self.assertEqual(len(attached[0][3]["tasks"]), 3)
        kinds = [e.kind for e in svc.repo.events(inc.id)]
        self.assertEqual(kinds.count("runbook"), 2)
        # incident.declared is still published last, after the runbooks
        self.assertEqual(svc.events.events[-1][0], "incident.declared")

    def test_attached_once_and_on_severity_change(self):
        svc, clock = runbook_service()
        inc = svc.declare(declaration(severity_slug="sev2"), "U0LEAD")
        self.assertEqual(svc.repo.runbooks_attached(inc.id), ["security-first-hour"])
        with self.assertRaises(IncidentError):
            svc.runbooks.attach(inc.id, "security-first-hour", "U0LEAD")
        with self.assertRaises(IncidentError):
            svc.runbooks.attach(inc.id, "nope", "U0LEAD")
        svc.post_update(inc.id, Update(status_slug="investigating", severity_slug="sev1", current_status="x",
                                  next_steps="y", next_update=NOW + timedelta(hours=1)), "U0LEAD")
        self.assertEqual(svc.repo.runbooks_attached(inc.id), ["security-first-hour", "sev1-exec-brief"])
        svc.post_update(inc.id, Update(status_slug="investigating", severity_slug="sev1", current_status="x",
                                  next_steps="y", next_update=NOW + timedelta(hours=1)), "U0LEAD")
        self.assertEqual(len([t for t in svc.repo.tasks(inc.id) if t.runbook == "sev1-exec-brief"]), 2)

    def test_progress_and_available(self):
        svc, _ = runbook_service()
        inc = svc.declare(declaration(type_slug="infrastructure", severity_slug="sev3"), "U0LEAD")
        self.assertEqual(svc.repo.runbooks_attached(inc.id), [])
        self.assertEqual(svc.runbooks.available(inc), [])
        sec = svc.declare(declaration(severity_slug="sev3"), "U0LEAD")
        self.assertEqual([r.id for r in svc.runbooks.available(sec)], ["ransomware"])
        tasks = svc.runbooks.attach(sec.id, "ransomware", "U0LEAD")
        svc.set_task_done(tasks[0].id, True, "U0LEAD")
        progress = {p["id"]: p for p in svc.runbooks.progress(sec.id)}
        self.assertEqual((progress["ransomware"]["done"], progress["ransomware"]["total"],
                          progress["ransomware"]["percent"]), (1, 2, 50))
        self.assertEqual(svc.runbooks.available(sec), [])

    def test_slash_command(self):
        svc, _ = runbook_service()
        inc = svc.declare(declaration(severity_slug="sev3"), "U0LEAD")
        said = []

        def run(text):
            handle_command({"text": text, "user_id": "U0LEAD", "channel_id": inc.channel_id, "trigger_id": "t"},
                           client=svc.slack, respond=said.append, service=svc, config=svc.config, now=NOW)

        run("runbook")
        self.assertIn("Security: first hour", said[-1])
        self.assertIn("/ir runbook ransomware", said[-1])
        run("runbook ransomware")
        self.assertIn("2 steps", said[-1])
        self.assertIn("ransomware", svc.repo.runbooks_attached(inc.id))
        run("runbook ransomware")
        self.assertIn("already attached", said[-1])


# ---- workflow actions ---------------------------------------------------------------------------------------

class ActionsTest(unittest.TestCase):
    def run_wf(self, step, http, env, config=None):
        svc, _ = runbook_service(config)
        inc = svc.declare(declaration(severity_slug="sev3"), "U0LEAD")
        wf = parse_workflow({"id": "x", "triggers": ["manual"], "steps": [step]}, svc.config)
        engine = WorkflowEngine(workflows=[wf], service=svc, session=http, submit=lambda fn, *a: fn(*a), env=env)
        engine.run_manual("x", inc.id, "U0LEAD")
        return svc, svc.repo.runs(workflow_id="x")[0]

    def test_attach_runbook_action_is_idempotent(self):
        step = {"action": "incident.attach_runbook", "runbook": "ransomware"}
        svc, run = self.run_wf(step, FakeHttp(), {})
        self.assertEqual(run.status, "succeeded", run.steps)
        self.assertIn("ransomware", svc.repo.runbooks_attached(1))
        engine = WorkflowEngine(workflows=[parse_workflow({"id": "y", "triggers": ["manual"], "steps": [step]},
                                                          svc.config)],
                                service=svc, session=FakeHttp(), submit=lambda fn, *a: fn(*a), env={})
        engine.run_manual("y", 1, "U0LEAD")
        again = svc.repo.runs(workflow_id="y")[0]
        self.assertEqual(again.status, "succeeded")
        self.assertIn("already attached", again.steps[0]["detail"])
        with self.assertRaises(WorkflowError):
            parse_workflow({"id": "z", "triggers": ["manual"],
                            "steps": [{"action": "incident.attach_runbook", "runbook": "nope"}]}, svc.config)

    def test_opsgenie_create_and_close(self):
        http = FakeHttp({("POST", "https://api.opsgenie.com/v2/alerts"): Resp(202, {"requestId": "r1"}),
                         ("POST", "https://api.eu.opsgenie.com/v2/alerts/IR-1/close?identifierType=alias"):
                             Resp(202, {"requestId": "r2"})})
        _, run = self.run_wf({"action": "opsgenie.alert", "api_key_env": "OG_KEY",
                              "message": "{{ incident.identifier }}: {{ incident.name }}",
                              "priority": "{{ 'P1' if incident.severity.slug == 'sev1' else 'P2' }}",
                              "responders": [{"type": "team", "name": "SecOps"}], "tags": ["security"]},
                             http, {"OG_KEY": "og-123"})
        self.assertEqual(run.status, "succeeded", run.steps)
        method, url, kw = http.calls[0]
        self.assertEqual(kw["headers"]["Authorization"], "GenieKey og-123")
        body = kw["json"]
        self.assertEqual((body["message"], body["alias"], body["priority"], body["responders"], body["tags"]),
                         ("IR-1: Phishing of finance team", "IR-1", "P2", [{"type": "team", "name": "SecOps"}],
                          ["security"]))
        _, run = self.run_wf({"action": "opsgenie.alert", "api_key_env": "OG_KEY", "alert_action": "close",
                              "region": "eu", "note": "Resolved in FirstResponder"}, http, {"OG_KEY": "og-123"})
        self.assertEqual(run.status, "succeeded", run.steps)
        self.assertEqual(http.calls[-1][1], "https://api.eu.opsgenie.com/v2/alerts/IR-1/close?identifierType=alias")
        _, run = self.run_wf({"action": "opsgenie.alert", "api_key_env": "OG_KEY", "message": "x"},
                             FakeHttp(), {"OG_KEY": "k"})
        self.assertEqual(run.status, "failed")
        self.assertIn("HTTP 404", run.steps[0]["error"])

    def test_opsgenie_validation(self):
        cfg = parse_config(CONFIG_RB)
        base = {"action": "opsgenie.alert", "api_key_env": "OG_KEY", "message": "x"}
        for bad in ({"api_key_env": "og key"}, {"alert_action": "delete"}, {"priority": "P9"}, {"region": "apac"},
                    {"responders": [{"type": "squad", "name": "x"}]}, {"responders": [{"type": "team"}]},
                    {"message": None, "alert_action": "create"}):
            step = {k: v for k, v in {**base, **bad}.items() if v is not None}
            with self.assertRaises(WorkflowError, msg=bad):
                parse_workflow({"id": "x", "triggers": ["manual"], "steps": [step]}, cfg)

    TEAM = "9cfb482a-81e3-4154-b5b9-2c805e70a02d"

    def test_linear(self):
        def answer(kw):
            return Resp(200, {"data": {"issueCreate": {"success": True, "issue": {
                "id": "x", "identifier": "SEC-7", "url": "https://linear.app/acme/issue/SEC-7/follow-up"}}}})

        http = FakeHttp({("POST", "https://api.linear.app/graphql"): answer})
        raw = {**CONFIG_RB, "custom_fields": [{"slug": "ticket", "name": "Ticket", "type": "text"}]}
        svc, run = self.run_wf({"action": "linear.create_issue", "api_key_env": "LINEAR_KEY", "team_id": self.TEAM,
                                "title": "{{ incident.identifier }} follow-up", "description": "**Markdown** ok",
                                "priority": 2, "save_to_field": "ticket"},
                               http, {"LINEAR_KEY": "lin_api_abc"}, raw)
        self.assertEqual(run.status, "succeeded", run.steps)
        kw = http.calls[0][2]
        self.assertEqual(kw["headers"]["Authorization"], "lin_api_abc")
        self.assertIn("issueCreate", kw["json"]["query"])
        self.assertEqual(kw["json"]["variables"]["input"],
                         {"teamId": self.TEAM, "title": "IR-1 follow-up", "description": "**Markdown** ok",
                          "priority": 2})
        self.assertEqual(svc.repo.get(1).custom_fields["ticket"], "SEC-7")
        self.assertIn("SEC-7", svc.slack.posts_to("C0INCIDENT")[-1]["text"])
        # an OAuth token is sent as a bearer token
        self.run_wf({"action": "linear.create_issue", "api_key_env": "K", "team_id": self.TEAM, "title": "t"},
                    http, {"K": "oauth-token"})
        self.assertEqual(http.calls[-1][2]["headers"]["Authorization"], "Bearer oauth-token")

    def test_linear_errors_and_validation(self):
        http = FakeHttp({("POST", "https://api.linear.app/graphql"):
                         Resp(200, {"errors": [{"message": "Team not found"}]})})
        _, run = self.run_wf({"action": "linear.create_issue", "api_key_env": "K", "team_id": self.TEAM,
                              "title": "t"}, http, {"K": "lin_api_x"})
        self.assertEqual(run.status, "failed")
        self.assertIn("Team not found", run.steps[0]["error"])
        http = FakeHttp({("POST", "https://api.linear.app/graphql"): Resp(200, {"data": {"issueCreate": {
            "success": True, "issue": {"identifier": "SEC-1", "url": "https://evil.example.com/x"}}}})})
        _, run = self.run_wf({"action": "linear.create_issue", "api_key_env": "K", "team_id": self.TEAM,
                              "title": "t"}, http, {"K": "lin_api_x"})
        self.assertEqual(run.status, "failed")
        cfg = parse_config(CONFIG_RB)
        base = {"action": "linear.create_issue", "api_key_env": "K", "team_id": self.TEAM, "title": "t"}
        for bad in ({"team_id": "SEC"}, {"priority": 7}, {"priority": True}, {"label_ids": ["bug"]},
                    {"project_id": "p"}, {"save_to_field": "nope"}, {"api_key_env": "lower"}):
            with self.assertRaises(WorkflowError, msg=bad):
                parse_workflow({"id": "x", "triggers": ["manual"], "steps": [{**base, **bad}]}, cfg)


# ---- web and API ------------------------------------------------------------------------------------------

PASSWORD = "correct horse battery"


class WebAndApiTest(unittest.TestCase):
    def setUp(self):
        import tempfile
        from pathlib import Path

        import yaml

        self.tmp = tempfile.TemporaryDirectory()
        path = Path(self.tmp.name) / "firstresponder.yaml"
        path.write_text(yaml.safe_dump(CONFIG_RB), encoding="utf-8")
        self.svc, self.clock = runbook_service()
        self.svc.events = None
        runtime = Runtime(config_path=path, service=self.svc, env={})
        app = FastAPI()
        create_api(service=self.svc, clock=self.clock, app=app)
        mount_web(app, runtime=runtime, store=SettingsStore(runtime, clock=self.clock), clock=self.clock,
                  throttle=auth.LoginThrottle())
        self.client = TestClient(app, follow_redirects=False)
        for name, role in (("admin", "admin"), ("view", "viewer")):
            auth.create_user(self.svc.repo, name, PASSWORD, role, now=NOW)
        self.a = self.svc.declare(declaration(), "U0LEAD")
        self.b = self.svc.declare(declaration(name="Secret thing", severity_slug="sev3", private=True), "U0LEAD")
        self.clock.now = NOW + timedelta(hours=3)
        self.svc.resolve(self.a.id, "Contained", "U0LEAD")

    def tearDown(self):
        self.tmp.cleanup()

    def login(self, name):
        self.client.cookies.clear()
        self.client.post("/login", data={"username": name, "password": PASSWORD, "next": "/"})

    def test_metrics_page_respects_private_incidents(self):
        self.login("admin")
        r = self.client.get("/metrics?days=30")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Median time to resolve", r.text)
        self.assertIn("3h", r.text.replace(" ", ""))
        self.assertIn('<div class="n">2</div>', r.text)          # both incidents, as admin
        self.assertIn("Security: first hour", r.text)
        self.login("view")
        r = self.client.get("/metrics?days=30&severity=nope&type=nope")
        self.assertEqual(r.status_code, 200)
        self.assertIn('<div class="n">1</div>', r.text)          # the private one is hidden from a viewer
        self.assertNotIn("style=", r.text)

    def test_metrics_csv(self):
        self.login("admin")
        r = self.client.get("/metrics.csv?days=30")
        self.assertEqual(r.status_code, 200)
        lines = r.text.strip().splitlines()
        self.assertTrue(lines[0].startswith("incident,type,severity"))
        self.assertEqual(len(lines), 3)
        self.assertIn("IR-1,security,sev1,resolved", lines[1])
        self.assertIn(",180,", lines[1])                          # 3 hours to resolve
        self.assertIn("investigating,2026-12-02T15:00:00+00:00,,,", lines[2])   # empty cells stay empty
        self.assertNotIn("'", r.text)

    def test_runbooks_tab_and_attach(self):
        self.login("admin")
        r = self.client.get(f"/incidents/{self.b.id}?tab=runbooks")
        self.assertEqual(r.status_code, 200)
        self.assertIn("Security: first hour", r.text)
        self.assertIn("Ransomware", r.text)
        csrf = re.search(r'name="csrf" value="([^"]+)"', r.text).group(1)
        r = self.client.post(f"/incidents/{self.b.id}/runbooks", data={"runbook": "ransomware", "csrf": csrf})
        self.assertEqual(r.status_code, 303)
        self.assertIn("ransomware", self.svc.repo.runbooks_attached(self.b.id))
        self.login("view")
        r = self.client.get(f"/incidents/{self.a.id}?tab=runbooks")
        self.assertNotIn('action="/incidents/1/runbooks"', r.text)   # viewers cannot attach

    def test_api(self):
        reader = {"Authorization": "Bearer " + create_key(self.svc.repo, "r", can_write=False, now=NOW)}
        writer = {"Authorization": "Bearer " + create_key(self.svc.repo, "w", can_write=True, now=NOW)}
        r = self.client.get("/api/v1/metrics?days=30", headers=reader)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["headline"]["declared"], 1)          # private incident hidden from this key
        self.assertEqual(r.json()["headline"]["ttr_median"], 3 * 3600)
        self.assertEqual(self.client.get("/api/v1/metrics?days=7", headers=reader).status_code, 422)
        r = self.client.get(f"/api/v1/incidents/{self.a.id}/runbooks", headers=reader)
        self.assertEqual([x["id"] for x in r.json()["attached"]], ["security-first-hour", "sev1-exec-brief"])
        self.assertEqual([x["id"] for x in r.json()["available"]], ["ransomware"])
        self.assertEqual(self.client.post(f"/api/v1/incidents/{self.a.id}/runbooks/ransomware",
                                          headers=reader).status_code, 403)
        r = self.client.post(f"/api/v1/incidents/{self.a.id}/runbooks/ransomware", headers=writer)
        self.assertEqual(r.status_code, 201)
        self.assertEqual(len(r.json()["steps"]), 2)
        self.assertEqual(self.client.post(f"/api/v1/incidents/{self.a.id}/runbooks/ransomware",
                                          headers=writer).status_code, 409)
        self.assertEqual(self.client.post(f"/api/v1/incidents/{self.a.id}/runbooks/nope",
                                          headers=writer).status_code, 404)


if __name__ == "__main__":
    unittest.main()
