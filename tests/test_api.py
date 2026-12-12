import unittest
from datetime import timedelta

from fastapi.testclient import TestClient

from firstresponder.api import create_api
from firstresponder.apikeys import create_key

from .fakes import NOW
from .test_platform import with_bus


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.svc, self.clock, self.received = with_bus()
        self.client = TestClient(create_api(service=self.svc, clock=self.clock))
        self.read = {"Authorization": "Bearer " + create_key(self.svc.repo, "reader", can_write=False, now=NOW)}
        self.write = {"Authorization": "Bearer " + create_key(self.svc.repo, "writer", can_write=True, now=NOW)}

    def declare(self, **overrides):
        body = {"name": "Suspicious OAuth app", "summary": "Consent grant from unknown tenant", "type": "security",
                "severity": "sev2", "current_status": "- App found", "next_steps": "- Revoke grant",
                "next_update_at": (NOW + timedelta(hours=1)).isoformat(), "lead": "U0LEAD"}
        body.update(overrides)
        return self.client.post("/api/v1/incidents", json=body, headers=self.write)

    def test_auth(self):
        self.assertEqual(self.client.get("/healthz").status_code, 200)
        self.assertEqual(self.client.get("/api/v1/incidents").status_code, 401)
        self.assertEqual(self.client.get("/api/v1/incidents", headers={"Authorization": "Bearer fr_wrongwrongwrong"}).status_code, 401)
        self.assertEqual(self.client.get("/api/v1/incidents", headers=self.read).status_code, 200)
        self.assertEqual(self.client.post("/api/v1/incidents", json={}, headers=self.read).status_code, 403)
        self.svc.repo.revoke_api_key("reader", NOW)
        self.assertEqual(self.client.get("/api/v1/incidents", headers=self.read).status_code, 401)

    def test_config(self):
        body = self.client.get("/api/v1/config", headers=self.read).json()
        self.assertIn({"slug": "security", "name": "Security"}, body["incident_types"])
        self.assertEqual(body["roles"][0], {"slug": "lead", "name": "Incident Lead"})

    def test_full_lifecycle(self):
        r = self.declare()
        self.assertEqual(r.status_code, 201, r.text)
        inc = r.json()["incident"]
        self.assertEqual((inc["identifier"], inc["lead"], inc["slack_channel"]["id"]), ("IR-1", "U0LEAD", "C0INCIDENT"))
        self.assertEqual(self.received[0]["actor"], "api:writer")
        self.assertIn("`api:writer`", self.svc.timeline(1))  # API actors are shown as text, not a broken mention

        r = self.client.post("/api/v1/incidents/1/updates", headers=self.write,
                             json={"severity": "sev1", "next_update_at": (NOW + timedelta(hours=2)).isoformat()})
        self.assertEqual(r.status_code, 200, r.text)
        self.assertEqual((r.json()["incident"]["severity"]["slug"], r.json()["incident"]["current_status"]),
                         ("sev1", "- App found"))  # omitted fields keep their values

        self.assertEqual(self.client.post("/api/v1/incidents/1/notes", json={"text": "Grant revoked"},
                                          headers=self.write).status_code, 201)
        r = self.client.post("/api/v1/incidents/1/roles", json={"roles": {"comms": "U0COMMS"}}, headers=self.write)
        self.assertEqual(r.json()["incident"]["roles"], {"comms": "U0COMMS"})
        self.assertEqual(r.json()["incident"]["lead"], "U0LEAD")

        r = self.client.post("/api/v1/incidents/1/resolve", json={"resolution": "Grant revoked"}, headers=self.write)
        self.assertEqual(r.json()["incident"]["status"]["slug"], "resolved")
        self.assertEqual(self.client.post("/api/v1/incidents/1/resolve", json={}, headers=self.write).status_code, 409)

        timeline = self.client.get("/api/v1/incidents/1/timeline", headers=self.read).json()["timeline"]
        self.assertIn("Grant revoked", [t["text"] for t in timeline])
        evts = self.client.get("/api/v1/events?after=0&limit=3", headers=self.read).json()
        self.assertEqual([e["type"] for e in evts["events"]],
                         ["incident.channel_created", "incident.declared", "incident.updated"])
        more = self.client.get(f"/api/v1/events?after={evts['next_after']}", headers=self.read).json()["events"]
        self.assertEqual(more[-1]["type"], "incident.resolved")

    def test_listing_and_paging(self):
        for i in range(3):
            self.declare(name=f"Incident {i}")
        self.svc.resolve(1, "", "U0X")
        page = self.client.get("/api/v1/incidents?limit=2", headers=self.read).json()
        self.assertEqual([i["id"] for i in page["incidents"]], [3, 2])
        rest = self.client.get(f"/api/v1/incidents?before_id={page['next_before_id']}", headers=self.read).json()
        self.assertEqual([i["id"] for i in rest["incidents"]], [1])
        open_ = self.client.get("/api/v1/incidents?state=open", headers=self.read).json()["incidents"]
        self.assertEqual([i["id"] for i in open_], [3, 2])
        self.assertEqual(self.client.get("/api/v1/incidents/99", headers=self.read).status_code, 404)

    def test_validation(self):
        for overrides in ({"type": "nope"}, {"severity": "sev9"}, {"lead": "alex"},
                          {"next_update_at": (NOW - timedelta(minutes=1)).isoformat()}, {"name": ""}):
            with self.subTest(overrides=overrides):
                self.assertEqual(self.declare(**overrides).status_code, 422)
        self.declare()
        bad_role = self.client.post("/api/v1/incidents/1/roles", json={"roles": {"janitor": "U0X"}}, headers=self.write)
        self.assertEqual(bad_role.status_code, 422)
        bad_status = self.client.post("/api/v1/incidents/1/updates", headers=self.write,
                                      json={"status": "resolved", "next_update_at": (NOW + timedelta(hours=1)).isoformat()})
        self.assertEqual(bad_status.status_code, 422)


if __name__ == "__main__":
    unittest.main()
