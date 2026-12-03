"""Custom forms: settings, Slack forms and requests, submissions, workflows, API, and lifecycle form layout."""

import json
import unittest
from datetime import timedelta

from fastapi.testclient import TestClient

from firstresponder import customforms, events, forms
from firstresponder.api import create_api
from firstresponder.apikeys import create_key
from firstresponder.commands import FORM_VIEW, handle_button, handle_command, handle_form_change, handle_submission
from firstresponder.config import ConfigError, parse_config
from firstresponder.customforms import FormsFlow
from firstresponder.events import EventBus
from firstresponder.messages import BTN_MORE
from firstresponder.scheduler import Scheduler
from firstresponder.workflows import WorkflowEngine, WorkflowError, parse_workflow

from .fakes import NOW
from .test_commands import payload
from .test_service import CONFIG, declaration, make

FIELDS = [
    {"slug": "data_categories", "name": "Data categories", "type": "multi_select",
     "options": ["PII", "Payment data", "Health data"], "forms": ["update"]},
    {"slug": "records_exposed", "name": "Records exposed", "type": "number", "forms": ["update"]},
    {"slug": "regulator_notified", "name": "Regulator notified", "type": "checkbox", "forms": ["update"]},
    {"slug": "regulator_name", "name": "Which regulator", "type": "text", "forms": ["update"],
     "show_when": {"fields": {"regulator_notified": True}}},
    {"slug": "material", "name": "Material", "type": "select", "options": ["Yes", "No", "Undetermined"],
     "forms": ["update"]},
    {"slug": "rationale", "name": "Rationale", "type": "textarea", "forms": ["update"]},
]
FORMS = [
    {"id": "breach-assessment", "title": "Breach assessment", "description": "Fill in once the scope is known.",
     "sections": [{"title": "Scope", "fields": ["data_categories", "records_exposed"]},
                  {"title": "Notification", "fields": ["regulator_notified", "regulator_name"]}],
     "required": ["data_categories"], "show_when": {"incident_types": ["data_breach"]}},
    {"id": "materiality", "title": "Materiality decision", "fields": ["material", "rationale"],
     "required": ["material"], "show_when": {"severities": ["sev1"]}, "available": "open", "post_to_channel": False},
]


def setup(extra=None):
    raw = {**CONFIG, "incident_types": {**CONFIG["incident_types"], "data_breach": {}},
           "custom_fields": FIELDS, "forms": FORMS, **(extra or {})}
    svc, clock = make(config=raw)
    svc.events = EventBus(svc.repo, svc.config, clock=clock)
    received = []
    svc.events.subscribe(received.append)
    svc.forms = FormsFlow(svc)
    return svc, clock, received


def state(**values):
    out = {}
    for slug, v in values.items():
        block = f"cf_{slug}"
        if isinstance(v, bool):
            out[block] = {"value": {"selected_options": [{"value": "true"}] if v else []}}
        elif isinstance(v, list):
            out[block] = {"value": {"selected_options": [{"value": x} for x in v]}}
        elif slug == "material":
            out[block] = {"value": {"selected_option": {"value": v}}}
        else:
            out[block] = {"value": {"value": None if v is None else str(v)}}
    return out


def submit(svc, view, values, user="U0LEAD"):
    acks = []
    handle_submission(FORM_VIEW, {**view, "state": {"values": values}}, user, service=svc, config=svc.config,
                      now=svc.clock(), ack=lambda **kw: acks.append(kw), notify=lambda t: acks.append({"note": t}))
    return acks


class ConfigTest(unittest.TestCase):
    def test_validation(self):
        base = {"incident_types": {"security": {}}, "custom_fields": FIELDS}
        c = parse_config({**base, "forms": [{"id": "x", "title": "X", "fields": ["material"]}],
                          "form_layout": {"update": {"hide": ["next_steps"]}}})
        self.assertEqual((c.form("x").fields, c.layout("update").hide), (("material",), ("next_steps",)))
        bad = [
            {"forms": [{"id": "x", "title": "A title much longer than allowed", "fields": ["material"]}]},
            {"forms": [{"id": "x", "title": "X", "fields": ["nope"]}]},
            {"forms": [{"id": "x", "title": "X", "fields": ["material"], "required": ["rationale"]}]},
            {"forms": [{"id": "x", "title": "X", "fields": ["regulator_notified"], "required": ["regulator_notified"]}]},
            {"forms": [{"id": "x", "title": "X", "fields": ["material", "material"]}]},
            {"forms": [{"id": "x", "title": "X", "fields": ["material"], "sections": []}]},
            {"forms": [{"id": "X!", "title": "X", "fields": ["material"]}]},
            {"forms": [{"id": "x", "title": "X", "fields": ["material"]}, {"id": "x", "title": "Y", "fields": ["rationale"]}]},
            {"forms": [{"id": "x", "title": "X", "fields": ["material"], "show_when": {"severities": ["sev9"]}}]},
            {"form_layout": {"declare": {"hide": ["name"]}}},
            {"form_layout": {"update": {"sections": [{"title": "S", "fields": ["nope"]}]}}},
            {"form_layout": {"other": {}}},
        ]
        for extra in bad:
            with self.assertRaises(ConfigError, msg=extra):
                parse_config({**base, **extra})


class SlackFormTest(unittest.TestCase):
    def setUp(self):
        self.svc, self.clock, self.received = setup()
        self.breach = self.svc.declare(declaration(type_slug="data-breach", severity_slug="sev2"), "U0LEAD")
        self.s = self.svc.slack

    def test_menu_and_card(self):
        card = str(self.s.posts_to("C0INCIDENT")[0]["blocks"])
        self.assertIn(":clipboard: Forms", card)  # a form applies, so the card's menu offers forms
        handle_button(BTN_MORE, f"forms:{self.breach.id}", user_id="U0LEAD", channel_id="C0INCIDENT", trigger_id="T",
                      client=self.s, service=self.svc, config=self.svc.config, now=self.clock.now)
        menu = str(self.s.called("chat_postEphemeral")[-1]["blocks"])
        self.assertIn("Breach assessment", menu)
        self.assertNotIn("Materiality decision", menu)  # only for SEV1
        other = self.svc.declare(declaration(type_slug="infrastructure", severity_slug="sev3"), "U0LEAD")
        card = [p for p in self.s.called("chat_postMessage") if p["channel"].startswith("C0INCIDENT")
                and "IR-2" in p["text"]][0]
        self.assertNotIn("Forms", str(card["blocks"]))
        self.assertEqual(self.svc.forms.menu(other.id)[1], [])

    def test_fill_in_with_sections_conditions_and_validation(self):
        replies = []
        handle_command(payload("form breach-assessment", channel=self.breach.channel_id), client=self.s,
                       respond=replies.append, service=self.svc, config=self.svc.config, now=self.clock.now)
        view = self.s.called("views_open")[-1]["view"]
        self.assertEqual((view["callback_id"], view["title"]["text"]), (FORM_VIEW, "Breach assessment"))
        headers = [b["text"]["text"] for b in view["blocks"] if b["type"] == "header"]
        self.assertEqual(headers, ["Scope", "Notification"])
        inputs = {b["block_id"]: b for b in view["blocks"] if b["type"] == "input"}
        self.assertEqual(list(inputs), ["cf_data_categories", "cf_records_exposed", "cf_regulator_notified"])
        self.assertFalse(inputs["cf_data_categories"]["optional"])
        self.assertTrue(inputs["cf_regulator_notified"].get("dispatch_action"))  # redraws for its dependant

        # ticking "Regulator notified" shows "Which regulator"
        handle_form_change({**view, "id": "V1", "state": {"values": state(regulator_notified=True)}}, client=self.s,
                           service=self.svc, config=self.svc.config, now=self.clock.now)
        redrawn = self.s.called("views_update")[-1]["view"]
        self.assertIn("cf_regulator_name", [b.get("block_id") for b in redrawn["blocks"]])

        acks = submit(self.svc, view, state(records_exposed="abc"))
        self.assertEqual(acks[0]["response_action"], "errors")
        self.assertEqual(set(acks[0]["errors"]), {"cf_data_categories", "cf_records_exposed"})

        acks = submit(self.svc, redrawn, state(data_categories=["PII"], records_exposed="1200", regulator_notified=True,
                                               regulator_name="ICO"))
        self.assertEqual(acks, [{}])
        inc = self.svc.repo.get(self.breach.id)
        self.assertEqual({k: inc.custom_fields[k] for k in ("data_categories", "records_exposed", "regulator_name")},
                         {"data_categories": ["PII"], "records_exposed": 1200, "regulator_name": "ICO"})
        self.assertIn("Breach assessment submitted. Data categories: PII; Records exposed: 1200",
                      self.svc.timeline(inc.id))
        posted = self.s.posts_to("C0INCIDENT")[-1]
        self.assertIn("*Records exposed*\\n1200", str(posted["blocks"]))
        types = [e["type"] for e in self.received]
        self.assertIn(events.FORM_SUBMITTED, types)
        self.assertEqual(types.count(events.CUSTOM_FIELD_CHANGED), 4)
        self.assertEqual(self.received[-1]["data"]["answers"]["records_exposed"], 1200)
        self.assertIn("Records exposed", str(self.s.called("chat_update")[-1]["blocks"]))  # card refreshed

    def test_requests_from_a_workflow_with_reminder(self):
        sev1 = self.svc.declare(declaration(type_slug="security", severity_slug="sev1"), "U0LEAD")
        self.svc.assign_roles(sev1.id, {"lead": "U0LEAD", "comms": "U0LEGAL1"}, "U0LEAD")
        wf = parse_workflow({"id": "ask-legal", "triggers": ["incident.declared"], "steps": [
            {"action": "incident.request_form", "form": "materiality", "assignee": "role:comms", "due_in_hours": 24,
             "note": "Needed for the 8-K decision on {{ incident.identifier }}."}]}, self.svc.config)
        engine = WorkflowEngine(workflows=[wf], service=self.svc, session=object(), submit=lambda fn, *a: fn(*a),
                                clock=self.clock)
        from firstresponder.events import incident_dict

        engine.on_event({"id": 1, "type": "incident.declared", "actor": "U0LEAD", "data": {},
                         "incident": incident_dict(sev1, self.svc.config, self.svc.repo.roles(sev1.id))})
        req = self.svc.repo.form_requests(sev1.id)[0]
        self.assertEqual((req.form_id, req.assignee, req.requested_by), ("materiality", "U0LEGAL1", "workflow:ask-legal"))
        ask = [p for p in self.s.called("chat_postMessage") if "fill in" in p["text"]][-1]
        self.assertIn("<@U0LEGAL1>", str(ask["blocks"]))
        self.assertIn("8-K decision on IR-2", str(ask["blocks"]))
        button = ask["blocks"][1]["elements"][0]
        self.assertEqual(button["value"], f"{sev1.id}:materiality:{req.id}")

        sched = Scheduler(self.svc, None, clock=self.clock)
        self.clock.now = NOW + timedelta(hours=25)
        self.assertEqual(sched.tick()["form_reminders"], [req.id])
        self.assertEqual(sched.tick()["form_reminders"], [])  # only once

        view = self.svc.forms.build_view("materiality", sev1.id, req.id)
        self.assertEqual(json.loads(view["private_metadata"])["request"], req.id)
        submit(self.svc, view, {**state(material="Yes"), "cf_rationale": {"value": {"value": "Customer data at scale"}}},
               user="U0LEGAL1")
        req = self.svc.repo.form_request(req.id)
        self.assertEqual(req.fulfilled_by, "U0LEGAL1")
        self.assertIn("submitted by <@U0LEGAL1>", self.s.called("chat_update")[-2]["text"])  # request message updated
        self.assertNotIn("Materiality decision submitted", str(self.s.posts_to("C0INCIDENT")[-1]))  # post_to_channel off

        self.svc.resolve(sev1.id, "done", "U0LEAD")
        with self.assertRaises(Exception):
            self.svc.forms.build_view("materiality", sev1.id)  # available: open only

    def test_workflow_validation(self):
        with self.assertRaises(WorkflowError):
            parse_workflow({"id": "x", "triggers": ["manual"], "steps": [{"action": "incident.request_form",
                                                                          "form": "nope"}]}, self.svc.config)
        with self.assertRaises(WorkflowError):
            parse_workflow({"id": "x", "triggers": ["manual"], "steps": [{"action": "incident.request_form",
                            "form": "materiality", "assignee": "role:chef"}]}, self.svc.config)


class LayoutTest(unittest.TestCase):
    def test_lifecycle_layout(self):
        svc, clock, _ = setup({"form_layout": {
            "declare": {"hide": ["current_status", "next_steps"]},
            "update": {"hide": ["next_steps"], "sections": [{"title": "Scope", "fields": ["records_exposed"]}]}}})
        view = forms.build_declare(svc.config, type_slug="security", next_update_default=NOW + timedelta(hours=1))
        ids = [b.get("block_id") for b in view["blocks"]]
        self.assertNotIn(forms.B_CURRENT, ids)
        self.assertNotIn(forms.B_NEXT, ids)
        inc = svc.declare(declaration(next_steps="Keep me"), "U0LEAD")
        view = forms.build_update(svc.config, inc, next_update_default=NOW + timedelta(hours=1))
        blocks = view["blocks"]
        self.assertNotIn(forms.B_NEXT, [b.get("block_id") for b in blocks])
        header = next(i for i, b in enumerate(blocks) if b["type"] == "header")
        self.assertEqual(blocks[header + 1]["block_id"], "cf_records_exposed")  # section order first
        values = {forms.B_STATUS: {"value": {"selected_option": {"value": "contained"}}},
                  forms.B_SEVERITY: {"value": {"selected_option": {"value": "sev1"}}},
                  forms.B_CURRENT: {"value": {"value": "Contained"}},
                  forms.B_UPDATE: {"value": {"selected_date_time": int((NOW + timedelta(hours=2)).timestamp())}}}
        upd, errors = forms.parse_update(values, svc.config, NOW, inc)
        self.assertEqual(errors, {})
        self.assertEqual((upd.current_status, upd.next_steps), ("Contained", "Keep me"))  # hidden input keeps its value


class ApiTest(unittest.TestCase):
    def test_forms_api(self):
        svc, clock, _ = setup()
        client = TestClient(create_api(service=svc, clock=clock))
        write = {"Authorization": "Bearer " + create_key(svc.repo, "w", can_write=True, now=NOW)}
        read = {"Authorization": "Bearer " + create_key(svc.repo, "r", can_write=False, now=NOW)}
        inc = svc.declare(declaration(type_slug="data-breach", severity_slug="sev1"), "U0LEAD")
        listing = client.get(f"/api/v1/incidents/{inc.id}/forms", headers=read).json()
        self.assertEqual([f["id"] for f in listing["forms"]], ["breach-assessment", "materiality"])
        self.assertTrue(listing["forms"][0]["fields"][0]["required"])
        url = f"/api/v1/incidents/{inc.id}/forms/breach-assessment"
        self.assertEqual(client.post(url, json={"answers": {}}, headers=read).status_code, 403)
        r = client.post(url, json={"answers": {"records_exposed": 5}}, headers=write)
        self.assertEqual((r.status_code, r.json()["detail"]), (422, {"answers": {"data_categories": "is required"}}))
        self.assertEqual(client.post(url, json={"answers": {"material": "Yes"}}, headers=write).status_code, 422)
        r = client.post(url, json={"answers": {"data_categories": ["PII"], "records_exposed": 5}}, headers=write)
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual(r.json()["submission"]["by"], "api:w")
        self.assertEqual(svc.repo.get(inc.id).custom_fields["records_exposed"], 5)
        other = svc.declare(declaration(type_slug="security", severity_slug="sev3"), "U0LEAD")
        r = client.post(f"/api/v1/incidents/{other.id}/forms/breach-assessment", json={"answers": {}}, headers=write)
        self.assertEqual(r.status_code, 422)
        self.assertIn("does not apply", r.json()["detail"])

    def test_strict_check_knows_form_events(self):
        from firstresponder.wftest import strict_problems

        svc, _, _ = setup()
        wf = parse_workflow({"id": "x", "triggers": ["form.submitted"], "steps": [
            {"action": "incident.add_note", "text": "{{ event.data.title }} by {{ event.actor }}"}]}, svc.config)
        self.assertEqual(strict_problems([wf], svc.config), [])
        self.assertTrue(customforms.parse_open_value("3:materiality:7") == (3, "materiality", 7))
