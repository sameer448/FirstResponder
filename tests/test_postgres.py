"""The same guarantees on PostgreSQL (CI runs these against a real server).

Set FIRSTRESPONDER_TEST_POSTGRES_URL, e.g.
postgresql+psycopg://postgres:postgres@localhost:5432/firstresponder_test,
to run them; otherwise they are skipped. Each test starts from an empty schema.
"""

import os
import threading
import unittest
from datetime import timedelta

from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, text

from firstresponder.db import Base, Repository
from firstresponder.events import EventBus
from firstresponder.migrate import upgrade
from firstresponder.workflows import LEASE, WorkflowEngine

from .fakes import NOW
from .test_durable_runs import NOTE_THEN_POST, ScriptedHTTP, wf
from .test_fields import FIELD_CONFIG
from .test_service import make
from .test_workflows import declare

URL = os.environ.get("FIRSTRESPONDER_TEST_POSTGRES_URL")


@unittest.skipUnless(URL, "set FIRSTRESPONDER_TEST_POSTGRES_URL to run the PostgreSQL tests")
class PostgresTest(unittest.TestCase):
    def setUp(self):
        engine = create_engine(URL)
        with engine.begin() as conn:
            conn.execute(text("DROP SCHEMA public CASCADE"))
            conn.execute(text("CREATE SCHEMA public"))
        engine.dispose()
        self.repo = Repository(URL)

    def tearDown(self):
        self.repo.engine.dispose()

    def test_migrations_match_the_models(self):
        with self.repo.engine.connect() as conn:
            self.assertEqual(compare_metadata(MigrationContext.configure(conn), Base.metadata), [])
        upgrade(self.repo.engine)   # idempotent

    def test_only_one_of_many_workers_claims_a_run(self):
        [run_id] = self.repo.enqueue_runs([{"workflow_id": "w", "trigger": "manual", "started_at": NOW}])
        wins, barrier = [], threading.Barrier(8)

        def worker(n):
            barrier.wait()
            if self.repo.claim_run(run_id, f"w{n}", now=NOW, lease_until=NOW + LEASE):
                wins.append(n)

        threads = [threading.Thread(target=worker, args=(n,)) for n in range(8)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(len(wins), 1)
        self.assertFalse(self.repo.save_run(run_id, "someone-else", status="succeeded"))   # fenced

    def test_duplicate_dispatch_and_once_per_incident_are_refused_by_the_database(self):
        event = self.repo.record_event(type="incident.declared", incident_id=None, actor="U0A", data={}, at=NOW,
                                       webhooks=[])
        row = {"workflow_id": "w", "trigger": "incident.declared", "started_at": NOW}
        self.assertEqual(len(self.repo.enqueue_runs([row], event_id=event.id, at=NOW)), 1)
        self.assertEqual(self.repo.enqueue_runs([row], event_id=event.id, at=NOW), [])          # same event again
        once = {**row, "workflow_id": "o", "trigger": "manual", "once_key": "o:1"}
        self.assertEqual(len(self.repo.enqueue_runs([once])), 1)
        self.assertEqual(self.repo.enqueue_runs([dict(once)]), [])                              # slot held
        self.assertEqual(self.repo.undispatched_events(NOW - timedelta(days=1)), [])

    def test_a_workflow_runs_end_to_end(self):
        svc, clock = make(FIELD_CONFIG)
        svc.repo = self.repo
        svc.events = EventBus(self.repo, svc.config, clock=clock)
        engine = WorkflowEngine(workflows=[wf(NOTE_THEN_POST, svc.config)], service=svc, session=ScriptedHTTP(200),
                                submit=lambda fn, *a: fn(*a), clock=clock, env={})
        svc.events.subscribe(engine.on_event)
        inc = declare(svc)
        [run] = self.repo.runs(incident_id=inc.id)
        self.assertEqual(run.status, "succeeded")
        self.assertIn("first step", svc.timeline(inc.id))
        self.assertEqual(self.repo.get(inc.id).is_drill, False)


if __name__ == "__main__":
    unittest.main()
