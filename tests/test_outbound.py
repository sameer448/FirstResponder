"""Outbound policy: secrets only through connections, and no internal destinations."""

import http.server
import threading
import unittest
from datetime import timedelta

import yaml

from firstresponder.config import ConfigError, parse_config
from firstresponder.outbound import BlockedDestination, guarded_session, public_address
from firstresponder.webhooks import WebhookDispatcher
from firstresponder.workflows import StepError, WorkflowError, _http, parse_workflow

from .fakes import NOW
from .test_fields import FIELD_CONFIG

SIEM = {"name": "siem", "url": "https://siem.example.com/api", "secrets": ["SIEM_TOKEN"]}
LOCAL = {"name": "pager", "url": "http://pager.internal:8081", "secrets": ["PAGER_AUTH"], "allow_private_network": True}


def config(**extra):
    return parse_config({**FIELD_CONFIG, "connections": [SIEM, LOCAL], **extra})


def step(**params):
    return parse_workflow({"id": "x", "triggers": ["incident.declared"], "steps": [params]}, config(), "x.yaml")


class _Ok(http.server.BaseHTTPRequestHandler):
    def do_POST(self):
        self.send_response(200)
        self.end_headers()

    do_GET = do_POST

    def log_message(self, *a):
        pass


class LocalServer:
    def __enter__(self):
        self.server = http.server.ThreadingHTTPServer(("127.0.0.1", 0), _Ok)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        return f"http://127.0.0.1:{self.server.server_port}"

    def __exit__(self, *a):
        self.server.shutdown()
        self.server.server_close()


class AddressTest(unittest.TestCase):
    def test_only_public_addresses_pass(self):
        for blocked in ("127.0.0.1", "10.1.2.3", "172.16.0.1", "192.168.1.1", "169.254.169.254", "100.64.0.1",
                        "0.0.0.0", "224.0.0.1", "::1", "fe80::1", "fd00::1", "::ffff:127.0.0.1",
                        "::ffff:169.254.169.254", "192.0.2.1", "not-an-ip"):
            self.assertFalse(public_address(blocked), blocked)
        for allowed in ("8.8.8.8", "1.1.1.1", "2606:4700:4700::1111"):
            self.assertTrue(public_address(allowed), allowed)

    def test_the_guard_checks_the_address_actually_connected_to(self):
        with LocalServer() as url:
            for target in (url, url.replace("127.0.0.1", "localhost")):
                with self.subTest(target), self.assertRaises(BlockedDestination):
                    guarded_session().post(target, timeout=5)
            self.assertEqual(guarded_session(allow_private_network=True).post(url, timeout=5).status_code, 200)

    def test_proxies_from_the_environment_are_ignored(self):
        self.assertFalse(guarded_session().trust_env)


class ConnectionConfigTest(unittest.TestCase):
    def test_connections_parse_and_cover_only_their_base(self):
        conn = config().connection("siem")
        self.assertTrue(conn.covers("https://siem.example.com/api"))
        self.assertTrue(conn.covers("https://siem.example.com/api/incidents?x=1"))
        self.assertFalse(conn.covers("https://siem.example.com/api-evil"))
        self.assertFalse(conn.covers("https://siem.example.com.evil.net/api"))

    def test_bad_connections(self):
        cases = {
            "plain base URL": {**SIEM, "url": "https://user:pw@siem.example.com"},
            "must use https": {**SIEM, "url": "http://siem.example.com"},
            "plain base URL ": {**SIEM, "url": "https://{{ x }}.example.com"},
            "environment variable names": {**SIEM, "secrets": ["lower"]},
            "own credentials": {**SIEM, "secrets": ["SLACK_BOT_TOKEN"]},
            "unknown keys": {**SIEM, "headers": {}},
        }
        for message, conn in cases.items():
            with self.subTest(message), self.assertRaisesRegex(ConfigError, message.strip()):
                parse_config({"connections": [conn]})
        with self.assertRaisesRegex(ConfigError, "own credentials"):   # the AI key, the webhook secret...
            parse_config({"ai": {"provider": "anthropic", "api_key_env": "AI_KEY"},
                          "connections": [{**SIEM, "secrets": ["AI_KEY"]}]})


class WorkflowValidationTest(unittest.TestCase):
    def test_secrets_only_through_a_connection_that_lists_them(self):
        ok = step(action="http.request", url="https://siem.example.com/api/in", connection="siem",
                  headers_from_env={"Authorization": "SIEM_TOKEN"})
        self.assertEqual(ok.steps[0].params["connection"], "siem")
        cases = {
            "name a connection": dict(url="https://siem.example.com/api/in", headers_from_env={"A": "SIEM_TOKEN"}),
            "does not list": dict(url="https://siem.example.com/api/in", connection="siem",
                                  headers_from_env={"A": "OTHER_TOKEN"}),
            "must start with connection siem": dict(url="https://evil.example.com/api", connection="siem",
                                                    headers_from_env={"A": "SIEM_TOKEN"}),
            "must start with connection siem ": dict(url="https://{{ incident.name }}/x", connection="siem"),
            "no connection 'nope'": dict(url="https://siem.example.com/api", connection="nope"),
            "own credentials": dict(url="https://siem.example.com/api/in", connection="siem",
                                    headers_from_env={"A": "SLACK_BOT_TOKEN"}),
            "fixed https": dict(url="{{ incident.custom_fields.link }}"),
        }
        for message, params in cases.items():
            with self.subTest(message), self.assertRaisesRegex(WorkflowError, message.strip()):
                step(action="http.request", **params)

    def test_provider_actions_cannot_name_firstresponders_own_secrets(self):
        with self.assertRaisesRegex(WorkflowError, "own credentials"):
            step(action="pagerduty.event", routing_key_env="SLACK_BOT_TOKEN", summary="x")
        with self.assertRaisesRegex(WorkflowError, "own credentials"):
            step(action="opsgenie.alert", api_key_env="DATABASE_URL", message="x")

    def test_jira_keys_go_to_atlassian_unless_a_connection_allows_more(self):
        base = dict(action="jira.create_issue", project="SEC", summary="s", email_env="JIRA_EMAIL",
                    token_env="JIRA_TOKEN")
        step(**base, base_url="https://acme.atlassian.net")
        for bad in ("https://evil.example.com", "https://acme.atlassian.net.evil.com", "http://acme.atlassian.net"):
            with self.subTest(bad), self.assertRaisesRegex(WorkflowError, "atlassian.net"):
                step(**base, base_url=bad)
        cfg = parse_config({**FIELD_CONFIG, "connections": [
            {"name": "jira", "url": "https://jira.acme.example", "secrets": ["JIRA_EMAIL", "JIRA_TOKEN"]}]})
        parse_workflow({"id": "j", "triggers": ["manual"], "steps": [
            {**base, "base_url": "https://jira.acme.example", "connection": "jira"}]}, cfg)


class RuntimeTest(unittest.TestCase):
    class Engine:
        def __init__(self, cfg, env):
            self.service = type("S", (), {"config": cfg})()
            self.env, self.public, self.private = env, Recorder(), Recorder()
            self.session, self.session_private = self.public, self.private

    def test_rendered_urls_must_stay_under_the_connection(self):
        engine = self.Engine(config(), {"SIEM_TOKEN": "t"})
        ctx = {"incident": {"name": "../../evil"}, "event": {}, "workflow": {}}
        params = {"url": "https://siem.example.com/api/{{ incident.name }}", "connection": "siem",
                  "headers_from_env": {"Authorization": "SIEM_TOKEN"}}
        _http(engine, ctx, params, 1)                                    # path templating is fine
        self.assertEqual(engine.public.calls[0][1], "https://siem.example.com/api/../../evil")
        with self.assertRaisesRegex(StepError, "not under connection"):
            _http(engine, {"incident": {"x": "https://evil.example.com"}, "event": {}, "workflow": {}},
                  {"url": "{{ incident.x }}", "connection": "siem"}, 1)

    def test_private_network_connections_use_the_unguarded_session(self):
        engine = self.Engine(config(), {"PAGER_AUTH": "a"})
        _http(engine, {"incident": {}, "event": {}, "workflow": {}},
              {"url": "http://pager.internal:8081/api/v2/generic/incoming", "connection": "pager",
               "headers_from_env": {"Authorization": "PAGER_AUTH"}}, 1)
        self.assertEqual((len(engine.private.calls), len(engine.public.calls)), (1, 0))


class Recorder:
    def __init__(self):
        self.calls = []

    def request(self, method, url, **kw):
        self.calls.append((method, url))
        return type("R", (), {"status_code": 200})()

    def post(self, url, **kw):
        return self.request("POST", url, **kw)


class WebhookTest(unittest.TestCase):
    def test_webhooks_to_internal_addresses_need_allow_private_network(self):
        from firstresponder.db import Repository

        with LocalServer() as url:
            for private, status in ((False, "pending"), (True, "delivered")):
                with self.subTest(private=private):
                    repo = Repository()
                    repo.record_event(type="incident.declared", incident_id=None, actor="U0A", data={}, at=NOW,
                                      webhooks=["siem"])
                    dispatcher = WebhookDispatcher(repo, {"siem": (url, "s")}, clock=lambda: NOW,
                                                   private={"siem"} if private else ())
                    dispatcher.deliver_due()
                    rows = repo.due_deliveries(NOW + timedelta(days=1))
                    if private:
                        self.assertEqual([(r[0].status, r[0].last_error) for r in rows], [])   # delivered
                    else:
                        self.assertIn("BlockedDestination", rows[0][0].last_error)


if __name__ == "__main__":
    unittest.main()
