"""Durable workflow runs: queued in the database, retried, resumed after a stop."""

import sqlite3
import tempfile
import textwrap
import threading
import unittest
from datetime import timedelta
from pathlib import Path

import yaml
from fastapi.testclient import TestClient
from sqlalchemy import create_engine, text

from firstresponder import events
from firstresponder.api import create_api
from firstresponder.apikeys import create_key
from firstresponder.db import Repository
from firstresponder.events import EventBus
from firstresponder.migrate import alembic_config
from firstresponder.workflows import (LEASE, STALE_EVENTS, TransientError, WorkflowEngine, WorkflowError,
                                      failure_kind, parse_workflow)

from .fakes import NOW
from .test_fields import FIELD_CONFIG
from .test_service import make
from . import test_web
from .test_workflows import declare

NOTE_THEN_POST = """
id: two-steps
triggers: [incident.declared]
steps:
  - action: incident.add_note
    text: first step
  - action: slack.post_message
    text: second step
"""

CALL_OUT = """
id: call-out
triggers: [incident.declared]
steps:
  - action: http.request
    url: https://hooks.example.com/in
{extra}
"""


class Resp:
    def __init__(self, status, headers=None):
        self.status_code, self.headers = status, headers or {}


class ScriptedHTTP:
    """Answers each request with the next status in the script (the last one repeats)."""

    def __init__(self, *statuses, headers=None):
        self.statuses, self.headers, self.requests = list(statuses), headers or {}, []

    def request(self, method, url, **kw):
        self.requests.append(url)
        status = self.statuses.pop(0) if len(self.statuses) > 1 else self.statuses[0]
        return Resp(status, self.headers if status == 429 else None)

    def post(self, url, **kw):
        return self.request("POST", url, **kw)


def wf(text, config):
    return parse_workflow(yaml.safe_load(textwrap.dedent(text)), config, "test.yaml")


def setup(*texts, http=None, inline=True):
    """An engine on a fresh service. inline=False leaves runs queued, as the worker threads would find them."""
    svc, clock = make(FIELD_CONFIG)
    bus = EventBus(svc.repo, svc.config, clock=clock)
    svc.events = bus
    queued = []
    engine = WorkflowEngine(workflows=[wf(t, svc.config) for t in texts], service=svc, session=http or ScriptedHTTP(200),
                            submit=(lambda fn, *a: fn(*a)) if inline else (lambda fn, *a: queued.append(a[0])),
                            clock=clock, env={}, jitter=lambda: 1.0)
    bus.subscribe(engine.on_event)
    return svc, engine, clock, queued


def only_run(svc, workflow_id=None):
    runs = svc.repo.runs(workflow_id=workflow_id)
    assert len(runs) == 1, runs
    return svc.repo.get_run(runs[0].id)


class QueueTest(unittest.TestCase):
    def test_a_matching_event_queues_a_run_that_a_worker_executes(self):
        svc, engine, clock, queued = setup(NOTE_THEN_POST, inline=False)
        inc = declare(svc)
        run = only_run(svc)
        self.assertEqual((run.status, run.next_step, queued), ("queued", 0, [run.id]))
        self.assertEqual(run.context["incident"]["id"], inc.id)
        self.assertEqual(engine.run_due(), 1)
        run = only_run(svc)
        self.assertEqual(run.status, "succeeded")
        self.assertEqual([s["status"] for s in run.steps], ["succeeded", "succeeded"])
        self.assertIsNone(run.lease_owner)
        self.assertEqual(engine.run_due(), 0)

    def test_a_queued_run_keeps_the_definition_it_was_queued_with(self):
        svc, engine, clock, _ = setup(NOTE_THEN_POST, inline=False)
        inc = declare(svc)
        engine.workflows = (wf(NOTE_THEN_POST.replace("first step", "edited later"), svc.config),)
        engine.run_due()
        timeline = svc.timeline(inc.id)
        self.assertIn("first step", timeline)
        self.assertNotIn("edited later", timeline)

    def test_events_left_undispatched_by_a_crash_are_picked_up_once(self):
        svc, engine, clock, _ = setup(NOTE_THEN_POST, inline=False)
        svc.events._subscribers.clear()           # the process "stops" after storing the event
        declare(svc)
        self.assertEqual(svc.repo.runs(), [])
        self.assertGreater(engine.dispatch_pending(), 0)
        self.assertEqual(engine.dispatch_pending(), 0)  # now dispatched: nothing left
        engine.on_event(events.payload_from_stored(svc.repo.events_after(0, 1)[0]))  # a duplicate delivery
        self.assertEqual(len(svc.repo.runs()), 1)

    def test_old_undispatched_events_are_not_run_after_a_long_outage(self):
        svc, engine, clock, _ = setup(NOTE_THEN_POST, inline=False)
        svc.events._subscribers.clear()
        declare(svc)
        clock.now = NOW + STALE_EVENTS + timedelta(minutes=1)
        self.assertEqual(engine.dispatch_pending(), 0)
        self.assertEqual(svc.repo.runs(), [])
        self.assertEqual(svc.repo.undispatched_events(NOW - timedelta(days=1)), [])

    def test_once_per_incident_cannot_be_taken_twice(self):
        svc, engine, clock, _ = setup("""
            id: once
            once_per_incident: true
            triggers: [incident.declared, incident.note_added]
            steps: [{action: slack.post_message, text: hi}]
        """, inline=False)
        inc = declare(svc)
        row = engine._run_row(engine.get("once"), {}, "incident.note_added", inc.id, "U0A")
        # Two events at the same moment, both past the "already ran?" check:
        self.assertEqual(engine._queue([dict(row)], event_id=None), [])
        self.assertEqual(len(svc.repo.runs(workflow_id="once")), 1)

    def test_a_failed_once_per_incident_run_frees_the_slot(self):
        svc, engine, clock, _ = setup(CALL_OUT.format(extra="") + "once_per_incident: true\n",
                                      http=ScriptedHTTP(400, 200))
        inc = declare(svc)
        self.assertEqual(only_run(svc).status, "failed")
        self.assertIsNone(only_run(svc).once_key)
        row = engine._run_row(engine.get("call-out"), {"incident": {}}, "manual", inc.id, "U0A")
        self.assertEqual(len(engine._queue([row])), 1)


class RetryTest(unittest.TestCase):
    def test_rate_limits_are_retried_for_any_action_honouring_retry_after(self):
        http = ScriptedHTTP(429, 200, headers={"Retry-After": "120"})
        svc, engine, clock, _ = setup(CALL_OUT.format(extra=""), http=http)
        declare(svc)
        run = only_run(svc)
        self.assertEqual((run.status, run.steps[0]["status"], run.steps[0]["error"]), ("queued", "retrying", "HTTP 429"))
        self.assertEqual(run.available_at, NOW + timedelta(seconds=120))
        clock.now = NOW + timedelta(seconds=60)
        self.assertEqual(engine.run_due(), 0)          # not before the service said
        clock.now = NOW + timedelta(seconds=121)
        self.assertEqual(engine.run_due(), 1)
        run = only_run(svc)
        self.assertEqual((run.status, run.steps[0]["attempts"]), ("succeeded", 2))
        self.assertEqual(len(http.requests), 2)

    def test_server_errors_are_not_retried_unless_the_step_is_safe_to_repeat(self):
        svc, *_ = setup(CALL_OUT.format(extra=""), http=ScriptedHTTP(503))
        declare(svc)
        self.assertEqual(only_run(svc).status, "failed")

        http = ScriptedHTTP(503)
        svc, engine, clock, _ = setup(CALL_OUT.format(extra="    safe_to_repeat: true"), http=http)
        declare(svc)
        for _ in range(5):
            clock.now += timedelta(minutes=10)
            engine.run_due()
        run = only_run(svc)
        self.assertEqual((run.status, run.steps[0]["attempts"]), ("failed", 3))   # 1 + 2 retries by default
        self.assertEqual(len(http.requests), 3)

    def test_retries_can_be_set_per_step(self):
        http = ScriptedHTTP(429)
        svc, engine, clock, _ = setup(CALL_OUT.format(extra="    retries: 0"), http=http)
        declare(svc)
        self.assertEqual(only_run(svc).status, "failed")
        self.assertEqual(len(http.requests), 1)
        with self.assertRaisesRegex(WorkflowError, "retries must be a whole number from 0 to 5"):
            wf(CALL_OUT.format(extra="    retries: 9"), svc.config)
        with self.assertRaisesRegex(WorkflowError, "safe_to_repeat must be true or false"):
            wf(CALL_OUT.format(extra="    safe_to_repeat: maybe"), svc.config)

    def test_pagerduty_is_retried_after_a_server_error(self):
        http = ScriptedHTTP(502, 202)
        svc, engine, clock, _ = setup("""
            id: page
            triggers: [incident.declared]
            steps:
              - action: pagerduty.event
                routing_key_env: PD_KEY
                summary: "{{ incident.name }}"
        """, http=http)
        engine.env = {"PD_KEY": "k"}
        declare(svc)
        clock.now = NOW + timedelta(minutes=1)
        engine.run_due()
        self.assertEqual(only_run(svc).status, "succeeded")
        self.assertEqual(len(http.requests), 2)

    def test_failure_kinds(self):
        import requests
        from slack_sdk.errors import SlackApiError
        from slack_sdk.web import SlackResponse

        def slack(status, error, headers=None):
            return SlackApiError(error, SlackResponse(client=None, http_verb="POST", api_url="", req_args={},
                                                      data={"ok": False, "error": error}, headers=headers or {},
                                                      status_code=status))

        self.assertEqual(failure_kind(slack(429, "ratelimited", {"Retry-After": "7"})), ("refused", 7.0))
        self.assertEqual(failure_kind(slack(200, "channel_not_found"))[0], "permanent")
        self.assertEqual(failure_kind(slack(503, "service_unavailable"))[0], "transient")
        self.assertEqual(failure_kind(requests.ConnectTimeout())[0], "refused")
        self.assertEqual(failure_kind(requests.ReadTimeout())[0], "transient")
        self.assertEqual(failure_kind(TransientError("HTTP 500"))[0], "transient")
        self.assertEqual(failure_kind(ValueError("bug"))[0], "permanent")


class RecoveryTest(unittest.TestCase):
    def interrupt(self, svc, engine, clock, step):
        """A worker claims the run, starts `step`, and the process dies (the lease is never renewed)."""
        run = only_run(svc)
        owner = "dead-worker"
        self.assertTrue(svc.repo.claim_run(run.id, owner, now=clock(), lease_until=clock() + LEASE))
        entries = [{"step": i, "action": "x", "status": "succeeded"} for i in range(step)]
        entries.append({"step": step, "action": run.definition["steps"][step]["action"], "status": "running",
                        "attempts": 1})
        svc.repo.save_run(run.id, owner, steps=entries, next_step=step)
        return run.id, owner

    def test_an_interrupted_step_that_is_not_safe_to_repeat_waits_for_a_person(self):
        svc, engine, clock, _ = setup(NOTE_THEN_POST, inline=False)
        inc = declare(svc)
        run_id, _ = self.interrupt(svc, engine, clock, 1)
        self.assertEqual(engine.recover(), 0)                      # the lease has not expired yet
        clock.now = NOW + LEASE + timedelta(seconds=1)
        self.assertEqual(engine.recover(), 1)
        run = svc.repo.get_run(run_id)
        self.assertEqual((run.status, run.steps[1]["status"]), ("needs_attention", "unknown"))
        self.assertIn("needs attention", svc.timeline(inc.id))
        self.assertIn("needs attention", svc.slack.posts_to("C0INCIDENT")[-1]["text"])
        self.assertEqual(engine.run_due(), 0)                       # nothing runs until someone decides

    def test_decisions_retry_skip_and_stop(self):
        for decision, status, posts in (("retry", "succeeded", 1), ("skip", "succeeded", 0), ("stop", "failed", 0)):
            with self.subTest(decision):
                svc, engine, clock, _ = setup(NOTE_THEN_POST, inline=False)
                declare(svc)
                run_id, _ = self.interrupt(svc, engine, clock, 1)
                clock.now = NOW + LEASE + timedelta(seconds=1)
                engine.recover()
                before = len([p for p in svc.slack.posts_to("C0INCIDENT") if p["text"] == "second step"])
                engine.resolve(run_id, decision, "web:admin")
                engine.run_due()
                run = svc.repo.get_run(run_id)
                after = len([p for p in svc.slack.posts_to("C0INCIDENT") if p["text"] == "second step"])
                self.assertEqual((run.status, after - before), (status, posts))
                self.assertEqual(run.steps[1]["decision"], f"{decision} by web:admin")
                with self.assertRaisesRegex(ValueError, "not waiting"):
                    engine.resolve(run_id, "retry", "web:admin")

    def test_an_interrupted_step_that_is_safe_to_repeat_is_repeated(self):
        http = ScriptedHTTP(200)
        svc, engine, clock, _ = setup(CALL_OUT.format(extra="    safe_to_repeat: true"), http=http, inline=False)
        declare(svc)
        run_id, _ = self.interrupt(svc, engine, clock, 0)
        clock.now = NOW + LEASE + timedelta(seconds=1)
        self.assertEqual(engine.recover(), 1)
        engine.run_due()
        run = svc.repo.get_run(run_id)
        self.assertEqual((run.status, run.steps[0]["attempts"], len(http.requests)), ("succeeded", 2, 1))

    def test_a_run_between_steps_resumes_without_repeating_finished_ones(self):
        svc, engine, clock, _ = setup(NOTE_THEN_POST, inline=False)
        inc = declare(svc)
        run = only_run(svc)
        svc.repo.claim_run(run.id, "dead", now=clock(), lease_until=clock() + LEASE)
        svc.add_note(inc.id, "first step", "workflow:two-steps")  # step 0 really happened
        svc.repo.save_run(run.id, "dead", steps=[{"step": 0, "action": "incident.add_note", "status": "succeeded"}],
                          next_step=1)
        clock.now = NOW + LEASE + timedelta(seconds=1)
        engine.recover()
        engine.run_due()
        self.assertEqual(svc.repo.get_run(run.id).status, "succeeded")
        self.assertEqual(svc.timeline(inc.id).count("first step"), 1)

    def test_a_worker_that_lost_its_lease_cannot_write(self):
        svc, engine, clock, _ = setup(NOTE_THEN_POST, inline=False)
        declare(svc)
        run_id, owner = self.interrupt(svc, engine, clock, 0)
        clock.now = NOW + LEASE + timedelta(seconds=1)
        engine.recover()                                            # add_note is not safe: needs attention
        engine.resolve(run_id, "retry", "web:admin")
        self.assertTrue(svc.repo.claim_run(run_id, "new-worker", now=clock(), lease_until=clock() + LEASE))
        self.assertFalse(svc.repo.save_run(run_id, owner, status="succeeded"))   # the old worker wakes up
        self.assertEqual(svc.repo.get_run(run_id).lease_owner, "new-worker")

    def test_stopping_hands_the_run_back_at_the_next_step(self):
        svc, engine, clock, _ = setup(NOTE_THEN_POST, inline=False)
        declare(svc)
        engine._stop.set()
        engine.run_due()
        run = only_run(svc)
        self.assertEqual((run.status, run.next_step, run.lease_owner), ("queued", 0, None))
        engine._stop.clear()
        engine.run_due()
        self.assertEqual(only_run(svc).status, "succeeded")


class RunSafetyTest(unittest.TestCase):
    PAGE = """
id: page
triggers: [incident.declared]
steps:
  - action: pagerduty.event
    routing_key_env: PD
    summary: "{{ incident.name }}"
  - action: incident.add_note
    text: paged
"""

    def test_a_retry_after_the_incident_was_resolved_is_cancelled(self):
        http = ScriptedHTTP(503, 202)
        svc, engine, clock, _ = setup(self.PAGE, http=http)
        engine.env = {"PD": "k"}
        inc = declare(svc)
        self.assertEqual(only_run(svc).status, "queued")                 # waiting to retry the page
        svc.resolve(inc.id, "fixed", "U0A")
        clock.now = NOW + timedelta(minutes=5)
        engine.run_due()
        run = only_run(svc)
        self.assertEqual((run.status, run.steps[0]["status"]), ("cancelled", "cancelled"))
        self.assertIn("resolved", run.steps[0]["error"])
        self.assertEqual(len(http.requests), 1)                          # no page after the resolve
        self.assertIsNone(run.once_key)

    def test_runs_started_by_the_resolve_still_retry(self):
        http = ScriptedHTTP(503, 202)
        svc, engine, clock, _ = setup(self.PAGE.replace("incident.declared", "incident.resolved")
                                      .replace("summary", "event_action: resolve\n    summary"), http=http)
        engine.env = {"PD": "k"}
        inc = declare(svc)
        svc.resolve(inc.id, "fixed", "U0A")
        clock.now = NOW + timedelta(minutes=5)
        engine.run_due()
        self.assertEqual(only_run(svc).status, "succeeded")
        self.assertEqual(len(http.requests), 2)

    def test_switching_a_workflow_off_cancels_its_waiting_runs(self):
        svc, engine, clock, _ = setup(NOTE_THEN_POST, inline=False)
        declare(svc)
        engine.workflows = (wf(NOTE_THEN_POST + "enabled: false\n", svc.config),)
        self.assertEqual(engine.cancel_switched_off(), 1)
        run = only_run(svc)
        self.assertEqual((run.status, run.steps[0]["error"]), ("cancelled", "the workflow was switched off or removed"))
        self.assertEqual(engine.run_due(), 0)
        self.assertNotIn("first step", svc.timeline(run.incident_id))

    def test_a_worker_checks_the_workflow_before_each_step(self):
        svc, engine, clock, _ = setup(NOTE_THEN_POST, inline=False)
        declare(svc)
        engine.workflows = ()                                            # removed
        engine.run_due()
        self.assertEqual(only_run(svc).status, "cancelled")

    def test_cancel_only_waiting_runs(self):
        svc, engine, clock, _ = setup(NOTE_THEN_POST, inline=False)
        declare(svc)
        run_id = only_run(svc).id
        self.assertTrue(engine.cancel(run_id, "web:admin"))
        self.assertEqual(only_run(svc).steps[0]["error"], "cancelled by web:admin")
        self.assertFalse(engine.cancel(run_id, "web:admin"))              # already finished

    def test_a_step_that_keeps_crashing_the_process_stops_being_repeated(self):
        http = ScriptedHTTP(200)
        svc, engine, clock, _ = setup(CALL_OUT.format(extra="    safe_to_repeat: true"), http=http, inline=False)
        declare(svc)
        run = only_run(svc)
        svc.repo.claim_run(run.id, "dead", now=clock(), lease_until=clock() + LEASE)
        svc.repo.save_run(run.id, "dead", steps=[{"step": 0, "action": "http.request", "status": "running",
                                                  "attempts": 3}])
        clock.now = NOW + LEASE + timedelta(seconds=1)
        engine.recover()
        run = only_run(svc)
        self.assertEqual((run.status, run.steps[0]["status"]), ("needs_attention", "unknown"))
        self.assertIn("all 3 attempts", run.steps[0]["error"])
        self.assertEqual(http.requests, [])


class ConcurrencyTest(unittest.TestCase):
    def test_worker_threads_run_queued_work_and_stop_cleanly(self):
        import time

        svc, clock = make(FIELD_CONFIG)
        tmp = tempfile.TemporaryDirectory()
        # A file database, as in production: the in-memory test database is one
        # connection, which threads must not share.
        svc.repo = Repository(f"sqlite:///{Path(tmp.name) / 'fr.db'}")
        svc.events = EventBus(svc.repo, svc.config, clock=clock)
        engine = WorkflowEngine(workflows=[wf(NOTE_THEN_POST, svc.config)], service=svc, session=ScriptedHTTP(200),
                                clock=clock, env={}, workers=2)
        svc.events.subscribe(engine.on_event)
        engine.start()
        try:
            declare(svc)
            deadline = time.monotonic() + 20
            while time.monotonic() < deadline and svc.repo.runs()[0].status != "succeeded":
                time.sleep(0.05)
            self.assertEqual(svc.repo.runs()[0].status, "succeeded")
        finally:
            engine.stop()
            svc.repo.engine.dispose()
            tmp.cleanup()
        self.assertEqual(engine._threads, [])

    def test_only_one_of_many_workers_claims_a_run(self):
        with tempfile.TemporaryDirectory() as tmp:
            repo = Repository(f"sqlite:///{Path(tmp) / 'fr.db'}")
            [run_id] = repo.enqueue_runs([{"workflow_id": "w", "trigger": "manual", "started_at": NOW}])
            wins, barrier = [], threading.Barrier(8)

            def worker(n):
                barrier.wait()
                if repo.claim_run(run_id, f"w{n}", now=NOW, lease_until=NOW + LEASE):
                    wins.append(n)

            threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
            for t in threads:
                t.start()
            for t in threads:
                t.join()
            self.assertEqual(len(wins), 1)
            repo.engine.dispose()


class MigrationTest(unittest.TestCase):
    def test_upgrade_marks_old_events_dispatched_and_running_runs_interrupted(self):
        from alembic import command

        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "fr.db"
            engine = create_engine(f"sqlite:///{path}")
            with engine.begin() as conn:
                command.upgrade(alembic_config(conn), "0009")
            con = sqlite3.connect(path)
            con.execute("INSERT INTO events (type, actor, data, occurred_at) VALUES "
                        "('incident.declared', 'U0A', '{}', '2026-12-01 10:00:00')")
            con.execute("INSERT INTO workflow_runs (workflow_id, trigger, status, steps, started_at) VALUES "
                        "('w', 'manual', 'running', '[]', '2026-12-01 10:00:00'), "
                        "('w', 'manual', 'succeeded', '[]', '2026-12-01 10:00:00')")
            con.commit()
            con.close()
            repo = Repository(f"sqlite:///{path}")
            with repo.engine.connect() as conn:
                self.assertEqual(conn.execute(text("SELECT count(*) FROM events WHERE dispatched_at IS NULL")).scalar(), 0)
                self.assertEqual([r[0] for r in conn.execute(text("SELECT status FROM workflow_runs ORDER BY id"))],
                                 ["interrupted", "succeeded"])
            repo.engine.dispose()
            engine.dispose()


class ApiTest(unittest.TestCase):
    def test_read_and_decide_on_a_run(self):
        svc, engine, clock, _ = setup(NOTE_THEN_POST, inline=False)
        declare(svc)
        run_id, _ = RecoveryTest.interrupt(RecoveryTest(), svc, engine, clock, 1)
        clock.now = NOW + LEASE + timedelta(seconds=1)
        engine.recover()
        client = TestClient(create_api(service=svc, clock=clock, engine=engine))
        read = {"Authorization": "Bearer " + create_key(svc.repo, "reader", can_write=False, now=NOW)}
        write = {"Authorization": "Bearer " + create_key(svc.repo, "writer", can_write=True, now=NOW)}
        body = client.get(f"/api/v1/workflow_runs/{run_id}", headers=read).json()["run"]
        self.assertEqual((body["status"], body["next_step"]), ("needs_attention", 1))
        self.assertEqual(client.post(f"/api/v1/workflow_runs/{run_id}/resolve", json={"decision": "skip"},
                                     headers=read).status_code, 403)
        self.assertEqual(client.post(f"/api/v1/workflow_runs/{run_id}/resolve", json={"decision": "explode"},
                                     headers=write).status_code, 422)
        r = client.post(f"/api/v1/workflow_runs/{run_id}/resolve", json={"decision": "skip"}, headers=write)
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["run"]["status"], "queued")
        self.assertEqual(client.post(f"/api/v1/workflow_runs/{run_id}/resolve", json={"decision": "skip"},
                                     headers=write).status_code, 409)
        self.assertEqual(client.get("/api/v1/workflow_runs/9999", headers=read).status_code, 404)
        engine.run_due()                                                  # the skipped run finishes
        self.assertEqual(client.post(f"/api/v1/workflow_runs/{run_id}/cancel", headers=write).status_code, 409)


class WebDecisionTest(unittest.TestCase):
    setUp = test_web.WebTest.setUp
    tearDown = test_web.WebTest.tearDown
    login = test_web.WebTest.login
    csrf = test_web.WebTest.csrf
    post = test_web.WebTest.post

    def stuck_run(self):
        engine = self.engine
        [run_id] = self.svc.repo.enqueue_runs([engine._run_row(engine.get("tag-vector"), {"incident": {}}, "manual",
                                                               self.inc.id, "U0LEAD")])
        self.svc.repo.claim_run(run_id, "dead", now=self.clock(), lease_until=self.clock() + LEASE)
        self.svc.repo.save_run(run_id, "dead", steps=[{"step": 0, "action": "incident.set_field", "status": "running",
                                                     "attempts": 1}])
        self.svc.repo.update_run_if(run_id, where_status="running", status="needs_attention")
        return run_id

    def test_runs_page_offers_the_decisions_and_applies_one(self):
        run_id = self.stuck_run()
        self.login("view")
        page = self.client.get("/runs").text
        self.assertIn("needs attention", page)
        self.assertNotIn("Retry step", page)                         # viewers cannot decide
        self.login("resp")
        self.assertIn("Retry step", self.client.get("/runs").text)
        r = self.post(f"/runs/{run_id}/resolve", {"decision": "skip"}, page="/runs")
        self.assertEqual(r.status_code, 303)
        run = self.svc.repo.get_run(run_id)
        self.assertEqual((run.status, run.steps[0]["decision"]), ("succeeded", "skip by web:resp"))
        r = self.post(f"/runs/{run_id}/resolve", {"decision": "skip"}, page="/runs")
        self.assertIn("not waiting", self.client.get(r.headers["location"]).text)

    def test_a_queued_run_can_be_cancelled(self):
        engine = self.engine
        [run_id] = self.svc.repo.enqueue_runs([engine._run_row(engine.get("tag-vector"), {"incident": {}}, "manual",
                                                               self.inc.id, "U0LEAD")])
        self.login("resp")
        self.assertIn("Cancel run", self.client.get("/runs").text)
        self.post(f"/runs/{run_id}/cancel", {}, page="/runs")
        self.assertEqual(self.svc.repo.get_run(run_id).status, "cancelled")
        r = self.post(f"/runs/{run_id}/cancel", {}, page="/runs")
        self.assertIn("Only a waiting run", self.client.get(r.headers["location"]).text)


if __name__ == "__main__":
    unittest.main()
