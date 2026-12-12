"""Phase 1: migrations, event log, webhooks, API keys."""

import json
import sqlite3
import tempfile
import unittest
from datetime import timedelta
from pathlib import Path

from alembic.autogenerate import compare_metadata
from alembic.migration import MigrationContext
from sqlalchemy import create_engine, inspect

from firstresponder import events
from firstresponder.apikeys import ApiKeyError, create_key, verify_key
from firstresponder.config import ConfigError, parse_config
from firstresponder.db import Base, Repository
from firstresponder.events import EventBus
from firstresponder.forms import Update
from firstresponder.migrate import upgrade
from firstresponder.webhooks import RETRY_DELAYS, WebhookDispatcher, verify

from .fakes import NOW
from .test_service import CONFIG, Clock, declaration, make


def with_bus(webhooks=None):
    config = parse_config({**CONFIG, "webhooks": webhooks or []})
    svc, clock = make(config={**CONFIG, "webhooks": webhooks or []})
    svc.events = EventBus(svc.repo, config, webhook_routes=config.webhook_routes, clock=clock)
    received = []
    svc.events.subscribe(received.append)
    return svc, clock, received


class MigrationTest(unittest.TestCase):
    def test_migrations_match_the_models(self):
        engine = create_engine("sqlite://")
        upgrade(engine)
        with engine.connect() as conn:
            diff = compare_metadata(MigrationContext.configure(conn), Base.metadata)
        self.assertEqual(diff, [])

    def test_upgrade_is_idempotent(self):
        engine = create_engine("sqlite://")
        upgrade(engine)
        upgrade(engine)

    def test_database_from_version_0_1_is_upgraded_in_place(self):
        with tempfile.TemporaryDirectory() as tmp:
            path = Path(tmp) / "old.db"
            # A 0.1 database: tables made by create_all, no alembic_version, with data in it.
            con = sqlite3.connect(path)
            con.executescript("""
                CREATE TABLE incidents (id INTEGER PRIMARY KEY, name VARCHAR(200) NOT NULL, summary TEXT NOT NULL,
                  type_slug VARCHAR(64) NOT NULL, severity_slug VARCHAR(64) NOT NULL, status_slug VARCHAR(64) NOT NULL,
                  channel_id VARCHAR(32) UNIQUE, channel_name VARCHAR(80), declared_by VARCHAR(32) NOT NULL,
                  lead_id VARCHAR(32), current_status TEXT NOT NULL, next_steps TEXT NOT NULL, next_update_at DATETIME,
                  zoom_url VARCHAR(500), reminder_id VARCHAR(64), kickoff_ts VARCHAR(32), update_count INTEGER NOT NULL,
                  resolution TEXT NOT NULL, created_at DATETIME NOT NULL, resolved_at DATETIME);
                CREATE TABLE timeline_events (id INTEGER PRIMARY KEY, incident_id INTEGER NOT NULL REFERENCES incidents(id),
                  at DATETIME NOT NULL, kind VARCHAR(32) NOT NULL, actor VARCHAR(32), text TEXT NOT NULL);
                CREATE TABLE incident_roles (incident_id INTEGER NOT NULL REFERENCES incidents(id), role_slug VARCHAR(64) NOT NULL,
                  user_id VARCHAR(32) NOT NULL, PRIMARY KEY (incident_id, role_slug));
                INSERT INTO incidents VALUES (1,'Old one','','security','sev1','investigating','C0OLD','ir-old','U1','U1',
                  '','',NULL,NULL,NULL,NULL,0,'','2026-12-01 10:00:00',NULL);
            """)
            con.commit()
            con.close()
            repo = Repository(f"sqlite:///{path}")
            self.assertEqual(repo.get(1).name, "Old one")
            tables = set(inspect(repo.engine).get_table_names())
            self.assertTrue({"events", "webhook_deliveries", "api_keys", "alembic_version"} <= tables)
            repo.engine.dispose()


class EventTest(unittest.TestCase):
    def test_lifecycle_publishes_events_in_order(self):
        svc, clock, received = with_bus()
        inc = svc.declare(declaration(), "U0DECLARER")
        clock.now = NOW + timedelta(minutes=5)
        svc.post_update(inc.id, Update("contained", "sev2", "x", "y", NOW + timedelta(hours=2)), "U0A")
        svc.post_update(inc.id, Update("contained", "sev2", "x", "y", NOW + timedelta(hours=3)), "U0A")
        svc.assign_roles(inc.id, {"lead": "U0NEW", "comms": "U0C"}, "U0A")
        svc.add_note(inc.id, "note", "U0A")
        clock.now = NOW + timedelta(hours=1)
        svc.resolve(inc.id, "fixed", "U0A")

        types = [e["type"] for e in received]
        self.assertEqual(types, [
            events.CHANNEL_CREATED, events.DECLARED,  # declared once setup is complete
            events.UPDATED, events.STATUS_CHANGED, events.SEVERITY_CHANGED,
            events.UPDATED,
            events.ROLES_CHANGED, events.LEAD_CHANGED,
            events.NOTE_ADDED, events.RESOLVED,
        ])
        by_type = {e["type"]: e for e in received}
        self.assertEqual(by_type[events.SEVERITY_CHANGED]["data"], {"from": "sev1", "to": "sev2"})
        self.assertEqual(received[5]["data"], {"update_number": 2, "changes": {}})
        self.assertEqual(by_type[events.ROLES_CHANGED]["data"]["changes"], {"comms": {"from": None, "to": "U0C"}})
        self.assertEqual(by_type[events.RESOLVED]["data"]["duration_seconds"], 3600)
        self.assertEqual(received[0]["data"]["channel_id"], "C0INCIDENT")
        declared = received[1]["incident"]
        self.assertEqual(declared["slack_channel"]["id"], "C0INCIDENT")  # declared carries the finished setup
        self.assertIsNotNone(svc.repo.get(inc.id).kickoff_ts)
        self.assertEqual(received[-1]["incident"]["status"], {"slug": "resolved", "name": "Resolved"})
        self.assertEqual(len(svc.repo.events_after(0, 100)), 10)
        self.assertEqual([e.type for e in svc.repo.events_after(8, 100)], [events.NOTE_ADDED, events.RESOLVED])

    def test_failing_subscriber_does_not_break_the_incident(self):
        svc, _, _ = with_bus()
        svc.events.subscribe(lambda e: 1 / 0)
        with self.assertLogs("firstresponder.events", "ERROR"):
            inc = svc.declare(declaration(), "U0D")
        self.assertIsNotNone(svc.repo.get(inc.id).channel_id)

    def test_webhook_deliveries_follow_event_filters(self):
        svc, _, _ = with_bus([
            {"name": "siem", "url": "https://siem.example.com/hook", "secret_env": "SIEM_SECRET"},
            {"name": "pager", "url": "https://pager.example.com/hook", "secret_env": "PAGER_SECRET",
             "events": ["incident.declared", "incident.severity_changed"]},
        ])
        svc.declare(declaration(), "U0D")
        queued = sorted((d.event_id, d.webhook) for d in svc.repo.deliveries())
        self.assertEqual(queued, [(1, "siem"), (2, "pager"), (2, "siem")])  # 1 = channel_created, 2 = declared


class FakeHTTP:
    def __init__(self, *outcomes):
        self.outcomes = list(outcomes)
        self.requests = []

    def post(self, url, **kw):
        self.requests.append({"url": url, **kw})
        outcome = self.outcomes.pop(0)
        if isinstance(outcome, Exception):
            raise outcome

        class R:
            status_code = outcome
        return R()


class DispatcherTest(unittest.TestCase):
    HOOK = [{"name": "siem", "url": "https://siem.example.com/hook", "secret_env": "SIEM_SECRET"}]

    def setUp(self):
        self.svc, self.clock, _ = with_bus(self.HOOK)
        self.svc.events.webhook_routes = lambda t: ["siem"] if t == events.DECLARED else []
        self.svc.declare(declaration(), "U0D")

    def dispatcher(self, http):
        return WebhookDispatcher(self.svc.repo, {"siem": ("https://siem.example.com/hook", "s3cret")},
                                 session=http, clock=self.clock)

    def test_signed_delivery(self):
        http = FakeHTTP(204)
        self.assertEqual(self.dispatcher(http).deliver_due(), 1)
        req = http.requests[0]
        h = req["headers"]
        self.assertEqual(h["X-FirstResponder-Event"], "incident.declared")
        self.assertTrue(verify("s3cret", h["X-FirstResponder-Timestamp"], req["data"], h["X-FirstResponder-Signature"],
                               now=NOW.timestamp()))
        self.assertFalse(verify("wrong", h["X-FirstResponder-Timestamp"], req["data"], h["X-FirstResponder-Signature"],
                                now=NOW.timestamp()))
        self.assertFalse(req["allow_redirects"])
        body = json.loads(req["data"])
        self.assertEqual((body["type"], body["incident"]["identifier"]), ("incident.declared", "IR-1"))
        self.assertEqual(self.svc.repo.deliveries()[0].status, "delivered")
        self.assertEqual(self.dispatcher(FakeHTTP()).deliver_due(), 0)

    def test_retries_then_gives_up(self):
        http = FakeHTTP(ConnectionError("refused"), *([500] * 5))
        d = self.dispatcher(http)
        for attempt, delay in enumerate(RETRY_DELAYS, start=1):
            d.deliver_due()
            row = self.svc.repo.deliveries()[0]
            self.assertEqual((row.status, row.attempts), ("pending", attempt))
            self.assertEqual(d.deliver_due(), 0)  # not due yet
            self.clock.now += delay
        d.deliver_due()
        row = self.svc.repo.deliveries()[0]
        self.assertEqual((row.status, row.attempts), ("failed", len(RETRY_DELAYS) + 1))
        self.assertIn("HTTP 500", row.last_error)

    def test_removed_webhook_fails_cleanly(self):
        d = WebhookDispatcher(self.svc.repo, {}, session=FakeHTTP(), clock=self.clock)
        d.deliver_due()
        self.assertEqual(self.svc.repo.deliveries()[0].status, "failed")


class ApiKeyTest(unittest.TestCase):
    def test_create_verify_revoke(self):
        repo = Repository()
        token = create_key(repo, "siem", can_write=False, now=NOW)
        self.assertTrue(token.startswith("fr_"))
        self.assertNotIn(token, str([(k.key_hash, k.prefix) for k in repo.api_keys()]))  # only a hash is stored
        key = verify_key(repo, token, now=NOW)
        self.assertEqual((key.name, key.can_write), ("siem", False))
        self.assertIsNotNone(repo.api_keys()[0].last_used_at)
        self.assertIsNone(verify_key(repo, token[:-1] + ("A" if token[-1] != "A" else "B"), now=NOW))
        self.assertIsNone(verify_key(repo, "nope", now=NOW))
        self.assertTrue(repo.revoke_api_key("siem", NOW))
        self.assertIsNone(verify_key(repo, token, now=NOW))
        self.assertFalse(repo.revoke_api_key("siem", NOW))

    def test_names(self):
        repo = Repository()
        create_key(repo, "ok-name", can_write=True, now=NOW)
        for bad in ("ok-name", "Has Caps", "", "x" * 25):
            with self.subTest(bad=bad), self.assertRaises(ApiKeyError):
                create_key(repo, bad, can_write=False, now=NOW)


class WebhookConfigTest(unittest.TestCase):
    def test_validation(self):
        good = {"name": "siem", "url": "https://x.example.com", "secret_env": "SIEM_SECRET"}
        self.assertEqual(parse_config({"webhooks": [good]}).webhook_routes("incident.resolved"), ["siem"])
        local = {**good, "url": "http://localhost:9000/h", "allow_private_network": True}
        self.assertTrue(parse_config({"webhooks": [local]}).webhooks[0].allow_private_network)
        for bad in ({**good, "url": "http://x.example.com"}, {**good, "url": "http://localhost:9000/h"},
                    {**good, "secret_env": "lower"},
                    {**good, "events": ["incident.exploded"]}, {**good, "secret": "inline"}):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                parse_config({"webhooks": [bad]})
        with self.assertRaises(ConfigError):
            parse_config({"webhooks": [good, good]})


if __name__ == "__main__":
    unittest.main()
