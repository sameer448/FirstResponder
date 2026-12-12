"""Phase 2: custom fields and forms."""

import unittest
from datetime import timedelta

from fastapi.testclient import TestClient

from firstresponder import events, fields, forms
from firstresponder.api import create_api
from firstresponder.apikeys import create_key
from firstresponder.commands import handle_form_change, handle_submission
from firstresponder.config import ConfigError, parse_config
from firstresponder.events import EventBus
from firstresponder.forms import Update

from .fakes import NOW
from .test_service import CONFIG, declaration, make

FIELDS = [
    {"slug": "affected_systems", "name": "Affected systems", "type": "multi_select",
     "options": ["Email", "VPN", "ERP"], "required": ["declare"], "description": "Pick all that apply"},
    {"slug": "customer_impact", "name": "Customer impact", "type": "checkbox", "forms": ["declare", "update"]},
    {"slug": "users_affected", "name": "Users affected", "type": "number"},
    {"slug": "attack_vector", "name": "Attack vector", "type": "select", "options": ["Phishing", "Malware", "Insider"],
     "show_when": {"incident_types": ["security"], "severities": ["sev1", "sev2"]}},
    {"slug": "detected_at", "name": "Detected at", "type": "datetime", "forms": ["declare"]},
    {"slug": "root_cause", "name": "Root cause", "type": "textarea", "forms": ["resolve"], "required": True},
    {"slug": "legal_contact", "name": "Legal contact", "type": "user", "forms": ["update", "resolve"]},
    {"slug": "ticket", "name": "Ticket", "type": "text", "show_on_pinned_message": False},
]
FIELD_CONFIG = {**CONFIG, "custom_fields": FIELDS,
                "connections": [{"name": "pager", "url": "https://pager.example.com", "secrets": ["PAGER_TOKEN"]}]}


def cfg():
    return parse_config(FIELD_CONFIG)


def state_for(view_blocks_values: dict) -> dict:
    """Build view.state.values from {block_id: element_state}."""
    return {block: {"value": s} for block, s in view_blocks_values.items()}


def declare_state(**overrides):
    base = {
        forms.B_NAME: {"value": "Credential phishing"}, forms.B_SUMMARY: {"value": "s"},
        forms.B_TYPE: {"selected_option": {"value": "security"}},
        forms.B_SEVERITY: {"selected_option": {"value": "sev1"}},
        forms.B_CURRENT: {"value": "a"}, forms.B_NEXT: {"value": "b"},
        forms.B_UPDATE: {"selected_date_time": int((NOW + timedelta(hours=1)).timestamp())},
        "cf_affected_systems": {"selected_options": [{"value": "VPN"}, {"value": "Email"}]},
        "cf_customer_impact": {"selected_options": [{"value": "yes"}]},
        "cf_users_affected": {"value": "12"},
        "cf_attack_vector": {"selected_option": {"value": "Phishing"}},
        "cf_detected_at": {"selected_date_time": int((NOW - timedelta(minutes=30)).timestamp())},
        "cf_ticket": {"value": "SEC-101"},
    }
    base.update(overrides)
    return state_for(base)


class ConfigTest(unittest.TestCase):
    def test_parses(self):
        c = cfg()
        f = c.custom_field("affected_systems")
        self.assertEqual((f.type, f.required_on, f.forms), ("multi_select", ("declare",), ("declare", "update")))
        self.assertEqual(c.custom_field("root_cause").required_on, ("resolve",))
        self.assertTrue(c.has_conditional_fields)
        self.assertFalse(parse_config(CONFIG).has_conditional_fields)

    def test_rejects(self):
        base = {"slug": "x", "name": "X", "type": "text"}
        for bad in (
            {**base, "slug": "Bad Slug"}, {**base, "type": "color"}, {**base, "name": ""},
            {**base, "forms": ["triage"]}, {**base, "forms": []},
            {**base, "required": ["resolve"]},  # not on the resolve form
            {**base, "type": "checkbox", "required": True},
            {**base, "type": "select"}, {**base, "type": "select", "options": ["a", "a"]},
            {**base, "options": ["a"]},
            {**base, "show_when": {"incident_types": ["nope"]}}, {**base, "show_when": {"status": ["x"]}},
            {**base, "colour": "red"},
        ):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                parse_config({**CONFIG, "custom_fields": [bad]})
        with self.assertRaises(ConfigError):
            parse_config({**CONFIG, "custom_fields": [base, base]})


class ValueTest(unittest.TestCase):
    def test_coerce(self):
        c = cfg()
        f = c.custom_field
        self.assertEqual(fields.coerce(f("users_affected"), "12"), 12)
        self.assertEqual(fields.coerce(f("users_affected"), 2.5), 2.5)
        self.assertEqual(fields.coerce(f("affected_systems"), ["VPN", "Email", "VPN"]), ["Email", "VPN"])
        self.assertEqual(fields.coerce(f("detected_at"), "2026-12-02T09:00:00-06:00"), "2026-12-02T15:00:00Z")
        self.assertEqual(fields.coerce(f("detected_at"), int(NOW.timestamp())), "2026-12-02T15:00:00Z")
        self.assertIsNone(fields.coerce(f("ticket"), "   "))
        for slug, bad in (("users_affected", "many"), ("users_affected", True), ("customer_impact", "yes"),
                          ("attack_vector", "Aliens"), ("affected_systems", "VPN"), ("legal_contact", "alex"),
                          ("detected_at", "2026-12-02T09:00:00"), ("ticket", "x" * 201)):
            with self.subTest(slug=slug, bad=bad), self.assertRaises(fields.FieldError):
                fields.coerce(f(slug), bad)

    def test_validate_required_hidden_unknown(self):
        defs = cfg().custom_fields
        changes, errors = fields.validate(defs, "declare", "security", "sev1", {})
        self.assertEqual(errors, {"affected_systems": "Affected systems is required"})
        _, errors = fields.validate(defs, "declare", "security", "sev3", {"affected_systems": ["VPN"],
                                                                         "attack_vector": "Phishing", "bogus": 1})
        self.assertIn("not on the declare form", errors["attack_vector"])  # hidden at sev3
        self.assertEqual(errors["bogus"], "is not a field")
        # update: a required-on-declare field is not required on update, and null clears
        changes, errors = fields.validate(defs, "update", "security", "sev1", {"ticket": None},
                                          {"ticket": "SEC-1"})
        self.assertEqual((changes, errors), ({"ticket": None}, {}))
        self.assertEqual(fields.apply({"ticket": "SEC-1", "x": 1}, changes), {"x": 1})
        # resolve: required root cause can come from the current values
        self.assertEqual(fields.validate(defs, "resolve", "security", "sev1", {}, {"root_cause": "x"})[1], {})


class SlackFormTest(unittest.TestCase):
    def test_every_type_round_trips_through_its_element(self):
        c = cfg()
        values = {"affected_systems": ["VPN"], "customer_impact": True, "users_affected": 3,
                  "attack_vector": "Malware", "detected_at": "2026-12-02T15:00:00Z", "root_cause": "Weak MFA",
                  "legal_contact": "U0LEGAL", "ticket": "SEC-9"}
        to_state = {
            "plain_text_input": lambda el: {"value": el.get("initial_value")},
            "number_input": lambda el: {"value": el.get("initial_value")},
            "checkboxes": lambda el: {"selected_options": el.get("initial_options", [])},
            "datetimepicker": lambda el: {"selected_date_time": el.get("initial_date_time")},
            "static_select": lambda el: {"selected_option": el.get("initial_option")},
            "multi_static_select": lambda el: {"selected_options": el.get("initial_options", [])},
            "users_select": lambda el: {"selected_user": el.get("initial_user")},
        }
        for f in c.custom_fields:
            with self.subTest(field=f.slug):
                el = fields.element(f, values[f.slug])
                self.assertEqual(el["action_id"], "value")
                state = {f.block_id: {"value": to_state[el["type"]](el)}}
                self.assertEqual(fields.coerce(f, fields.read_slack(f, state)), values[f.slug])

    def test_declare_form_shows_fields_for_type_and_severity(self):
        c = cfg()
        view = forms.build_declare(c, type_slug="security", severity_slug="sev1", next_update_default=NOW)
        ids = [b["block_id"] for b in view["blocks"]]
        self.assertEqual(ids[-7:-1], ["cf_affected_systems", "cf_customer_impact", "cf_users_affected",
                                    "cf_attack_vector", "cf_detected_at", "cf_ticket"])
        self.assertEqual(ids[-1], forms.B_PRIVATE)
        self.assertNotIn("cf_root_cause", ids)  # resolve-only
        self.assertNotIn("cf_legal_contact", ids)  # update/resolve only
        blocks = {b["block_id"]: b for b in view["blocks"]}
        self.assertFalse(blocks["cf_affected_systems"]["optional"])
        self.assertEqual(blocks["cf_affected_systems"]["hint"]["text"], "Pick all that apply")
        self.assertTrue(blocks[forms.B_TYPE]["dispatch_action"])
        self.assertTrue(blocks[forms.B_SEVERITY]["dispatch_action"])
        low = forms.build_declare(c, type_slug="security", severity_slug="sev3", next_update_default=NOW)
        self.assertNotIn("cf_attack_vector", [b["block_id"] for b in low["blocks"]])

    def test_no_live_rerender_without_conditional_fields(self):
        view = forms.build_declare(parse_config(CONFIG), type_slug="security", next_update_default=NOW)
        self.assertNotIn("dispatch_action", {k for b in view["blocks"] for k in b})

    def test_parse_declare(self):
        decl, errors = forms.parse_declare(declare_state(), cfg(), NOW)
        self.assertEqual(errors, {})
        self.assertEqual(decl.custom_fields, {
            "affected_systems": ["Email", "VPN"], "customer_impact": True, "users_affected": 12,
            "attack_vector": "Phishing", "detected_at": "2026-12-02T14:30:00Z", "ticket": "SEC-101"})
        _, errors = forms.parse_declare(declare_state(cf_affected_systems={"selected_options": []},
                                                      cf_users_affected={"value": "lots"}), cfg(), NOW)
        self.assertEqual(set(errors), {"cf_affected_systems", "cf_users_affected"})
        # a value left in a field that is now hidden (severity lowered) is ignored, not stored
        decl, _ = forms.parse_declare(declare_state(**{forms.B_SEVERITY: {"selected_option": {"value": "sev3"}}}),
                                      cfg(), NOW)
        self.assertNotIn("attack_vector", decl.custom_fields)


def service_with_fields():
    svc, clock = make(FIELD_CONFIG)
    received = []
    svc.events = EventBus(svc.repo, svc.config, clock=clock)
    svc.events.subscribe(received.append)
    return svc, clock, received


class ServiceTest(unittest.TestCase):
    def setUp(self):
        self.svc, self.clock, self.received = service_with_fields()
        decl, _ = forms.parse_declare(declare_state(), self.svc.config, NOW)
        self.inc = self.svc.declare(decl, "U0D")
        self.s = self.svc.slack

    def test_values_are_stored_and_shown_on_the_pinned_message(self):
        self.assertEqual(self.svc.repo.get(self.inc.id).custom_fields["users_affected"], 12)
        kickoff = str(self.s.posts_to("C0INCIDENT")[0]["blocks"])
        self.assertIn("*Affected systems*\\nEmail, VPN", kickoff)
        self.assertIn("*Customer impact*\\nYes", kickoff)
        self.assertIn("*Detected at*\\n<!date^", kickoff)
        self.assertNotIn("SEC-101", kickoff)  # show_on_pinned_message: false
        self.assertEqual(self.received[0]["incident"]["custom_fields"]["attack_vector"], "Phishing")

    def test_update_merges_reports_and_publishes_changes(self):
        upd = Update("contained", "sev1", "x", "y", NOW + timedelta(hours=2),
                     {"users_affected": 40, "customer_impact": False, "legal_contact": "U0LEGAL"})
        inc = self.svc.post_update(self.inc.id, upd, "U0A")
        self.assertEqual(inc.custom_fields["affected_systems"], ["Email", "VPN"])  # untouched
        self.assertEqual((inc.custom_fields["users_affected"], inc.custom_fields["legal_contact"]), (40, "U0LEGAL"))
        post = str(self.s.posts_to("C0INCIDENT")[-1]["blocks"])
        self.assertIn("*Users affected:* ~12~ → *40*", post)
        self.assertIn("*Customer impact:* ~Yes~ → *No*", post)
        self.assertIn("*Legal contact:* ~_not set_~ → *<@U0LEGAL>*", post)
        changed = [e["data"] for e in self.received if e["type"] == events.CUSTOM_FIELD_CHANGED]
        self.assertEqual({c["field"]: (c["from"], c["to"]) for c in changed},
                         {"users_affected": (12, 40), "customer_impact": (True, False), "legal_contact": (None, "U0LEGAL")})
        updated = [e for e in self.received if e["type"] == events.UPDATED][-1]
        self.assertEqual(updated["data"]["changes"]["custom_fields"]["users_affected"], {"from": 12, "to": 40})
        self.assertIn("<@U0LEGAL>", str(self.s.called("chat_update")[-1]["blocks"]))

    def test_resolve_form_requires_root_cause(self):
        handle = lambda values, acks, notes: handle_submission(
            forms.RESOLVE, {"state": {"values": values}, "private_metadata": str(self.inc.id)}, "U0A",
            service=self.svc, config=self.svc.config, now=NOW, ack=lambda **kw: acks.append(kw), notify=notes.append)
        acks, notes = [], []
        handle(state_for({forms.B_RESOLUTION: {"value": "done"}}), acks, notes)
        self.assertEqual(acks[0]["errors"], {"cf_root_cause": "Root cause is required"})
        self.assertIsNone(self.svc.repo.get(self.inc.id).resolved_at)
        handle(state_for({forms.B_RESOLUTION: {"value": "done"}, "cf_root_cause": {"value": "No MFA on VPN"}}),
               acks, notes)
        inc = self.svc.repo.get(self.inc.id)
        self.assertIsNotNone(inc.resolved_at)
        self.assertEqual(inc.custom_fields["root_cause"], "No MFA on VPN")

    def test_update_form_prefills_and_rerenders_on_severity_change(self):
        view = forms.build_update(self.svc.config, self.inc, next_update_default=NOW + timedelta(hours=1))
        blocks = {b["block_id"]: b for b in view["blocks"]}
        self.assertEqual(blocks["cf_users_affected"]["element"]["initial_value"], "12")
        self.assertIn("cf_attack_vector", blocks)
        view.update(id="V1", hash="h1", state={"values": state_for({forms.B_SEVERITY: {"selected_option": {"value": "sev4"}}})})
        handle_form_change(view, client=self.s, service=self.svc, config=self.svc.config, now=NOW)
        updated = self.s.called("views_update")[-1]
        self.assertEqual((updated["view_id"], updated["hash"]), ("V1", "h1"))
        self.assertNotIn("cf_attack_vector", [b["block_id"] for b in updated["view"]["blocks"]])

    def test_declare_form_rerenders_on_type_change(self):
        view = forms.build_declare(self.svc.config, type_slug="infrastructure", severity_slug="sev1",
                                   next_update_default=NOW)
        self.assertNotIn("cf_attack_vector", [b["block_id"] for b in view["blocks"]])
        view.update(id="V2", hash="h2", state={"values": state_for({
            forms.B_TYPE: {"selected_option": {"value": "security"}},
            forms.B_SEVERITY: {"selected_option": {"value": "sev1"}}})})
        handle_form_change(view, client=self.s, service=self.svc, config=self.svc.config, now=NOW)
        self.assertIn("cf_attack_vector", [b["block_id"] for b in self.s.called("views_update")[-1]["view"]["blocks"]])


DYNAMIC = FIELDS + [
    {"slug": "phishing_sender", "name": "Phishing sender", "type": "text", "required": ["declare"],
     "show_when": {"fields": {"attack_vector": "Phishing"}}},
    {"slug": "customers_affected", "name": "Customers affected", "type": "number",
     "show_when": {"fields": {"customer_impact": True}}},
    {"slug": "sender_blocked", "name": "Sender blocked", "type": "checkbox",
     "show_when": {"fields": {"attack_vector": ["Phishing"]}}},
    {"slug": "block_ticket", "name": "Block ticket", "type": "text",
     "show_when": {"fields": {"sender_blocked": True}}},
]
DYNAMIC_CONFIG = {**CONFIG, "custom_fields": DYNAMIC}


def slugs(view):
    return [b["block_id"] for b in view["blocks"] if b["block_id"].startswith("cf_")]


class DynamicFieldsTest(unittest.TestCase):
    def setUp(self):
        self.config = parse_config(DYNAMIC_CONFIG)
        self.defs = self.config.custom_fields

    def test_config_rules(self):
        self.assertEqual(self.config.custom_field("phishing_sender").when_fields, (("attack_vector", ("Phishing",)),))
        self.assertEqual(self.config.custom_field("customers_affected").when_fields, (("customer_impact", (True,)),))
        later = {"slug": "early", "name": "Early", "type": "text", "show_when": {"fields": {"late": "x"}}}
        for bad in (
            [later, {"slug": "late", "name": "Late", "type": "select", "options": ["x"]}],  # controller defined after
            [{"slug": "t", "name": "T", "type": "text"},
             {"slug": "d", "name": "D", "type": "text", "show_when": {"fields": {"t": "x"}}}],  # text can't control
            [{"slug": "s", "name": "S", "type": "select", "options": ["a"]},
             {"slug": "d", "name": "D", "type": "text", "show_when": {"fields": {"s": "b"}}}],  # not an option
            [{"slug": "c", "name": "C", "type": "checkbox"},
             {"slug": "d", "name": "D", "type": "text", "show_when": {"fields": {"c": "yes"}}}],  # not a boolean
            [{"slug": "c", "name": "C", "type": "checkbox", "forms": ["update"]},
             {"slug": "d", "name": "D", "type": "text", "show_when": {"fields": {"c": True}}}],  # declare needs controller on declare
        ):
            with self.subTest(bad=bad), self.assertRaises(ConfigError):
                parse_config({**CONFIG, "custom_fields": bad})

    def test_active_fields_follow_answers_and_chains(self):
        def active(values, sev="sev1"):
            return {f.slug for f in fields.active_fields(self.defs, "security", sev, values)}

        self.assertNotIn("phishing_sender", active({"attack_vector": "Malware"}))
        self.assertTrue({"phishing_sender", "sender_blocked"} <= active({"attack_vector": "Phishing"}))
        self.assertIn("block_ticket", active({"attack_vector": "Phishing", "sender_blocked": True}))
        # chain: block_ticket depends on sender_blocked, which depends on attack_vector
        self.assertNotIn("block_ticket", active({"attack_vector": "Malware", "sender_blocked": True}))
        # attack_vector itself is hidden at sev3, so everything under it is too
        self.assertNotIn("phishing_sender", active({"attack_vector": "Phishing"}, sev="sev3"))
        self.assertIn("customers_affected", active({"customer_impact": True}))
        self.assertNotIn("customers_affected", active({}))

    def test_forms_show_dependents_and_mark_controllers(self):
        view = forms.build_declare(self.config, type_slug="security", severity_slug="sev1", next_update_default=NOW)
        self.assertNotIn("cf_phishing_sender", slugs(view))
        blocks = {b["block_id"]: b for b in view["blocks"]}
        self.assertTrue(blocks["cf_attack_vector"].get("dispatch_action"))
        self.assertTrue(blocks["cf_customer_impact"].get("dispatch_action"))
        self.assertNotIn("dispatch_action", blocks["cf_users_affected"])
        view = forms.build_declare(self.config, type_slug="security", severity_slug="sev1", next_update_default=NOW,
                                   answers={"attack_vector": "Phishing", "customer_impact": True})
        shown = {b["block_id"]: b for b in view["blocks"]}
        self.assertFalse(shown["cf_phishing_sender"]["optional"])
        self.assertIn("cf_customers_affected", shown)

    def test_validation_uses_the_answers_just_given(self):
        base = {"affected_systems": ["Email"]}
        _, errors = fields.validate(self.defs, "declare", "security", "sev1", {**base, "attack_vector": "Phishing"})
        self.assertEqual(errors, {"phishing_sender": "Phishing sender is required"})
        changes, errors = fields.validate(self.defs, "declare", "security", "sev1",
                                          {**base, "attack_vector": "Phishing", "phishing_sender": "a@evil.example"})
        self.assertEqual((errors, changes["phishing_sender"]), ({}, "a@evil.example"))
        _, errors = fields.validate(self.defs, "declare", "security", "sev1",
                                    {**base, "attack_vector": "Malware", "phishing_sender": "a@evil.example"})
        self.assertIn("show_when conditions are not met", errors["phishing_sender"])

    def test_slack_ignores_answers_left_in_fields_that_were_hidden(self):
        state = declare_state(cf_attack_vector={"selected_option": {"value": "Malware"}},
                              cf_phishing_sender={"value": "stale@evil.example"})
        decl, errors = forms.parse_declare(state, self.config, NOW)
        self.assertEqual(errors, {})
        self.assertNotIn("phishing_sender", decl.custom_fields)

    def test_changing_a_controller_redraws_the_declare_form(self):
        svc, _ = make(DYNAMIC_CONFIG)
        view = forms.build_declare(self.config, type_slug="security", severity_slug="sev1", next_update_default=NOW)
        view.update(id="V3", hash="h3", state={"values": declare_state(
            cf_attack_vector={"selected_option": {"value": "Phishing"}})})
        handle_form_change(view, client=svc.slack, service=svc, config=self.config, now=NOW)
        self.assertIn("cf_phishing_sender", slugs(svc.slack.called("views_update")[-1]["view"]))

    def test_update_form_redraws_from_stored_and_new_answers(self):
        svc, _ = make(DYNAMIC_CONFIG)
        decl, errors = forms.parse_declare(declare_state(cf_customer_impact={"selected_options": []},
                                                         cf_attack_vector={"selected_option": {"value": "Malware"}}),
                                           svc.config, NOW)
        inc = svc.declare(decl, "U0D")
        view = forms.build_update(svc.config, inc, next_update_default=NOW + timedelta(hours=1))
        self.assertNotIn("cf_customers_affected", slugs(view))
        view.update(id="V4", hash="h4", state={"values": state_for({
            forms.B_SEVERITY: {"selected_option": {"value": "sev1"}},
            "cf_customer_impact": {"selected_options": [{"value": "yes"}]}})})
        handle_form_change(view, client=svc.slack, service=svc, config=svc.config, now=NOW)
        self.assertIn("cf_customers_affected", slugs(svc.slack.called("views_update")[-1]["view"]))

    def test_pinned_message_hides_values_whose_conditions_no_longer_hold(self):
        svc, _ = make(DYNAMIC_CONFIG)
        decl, _ = forms.parse_declare(declare_state(cf_attack_vector={"selected_option": {"value": "Phishing"}},
                                                    cf_phishing_sender={"value": "x@evil.example"}), svc.config, NOW)
        inc = svc.declare(decl, "U0D")
        self.assertIn("x@evil.example", str(svc.slack.posts_to("C0INCIDENT")[0]["blocks"]))
        svc.post_update(inc.id, Update("contained", "sev4", "", "", NOW + timedelta(hours=1)), "U0D")
        pinned = str(svc.slack.called("chat_update")[-1]["blocks"])
        self.assertNotIn("x@evil.example", pinned)  # attack vector (and so the sender) no longer applies at sev4
        self.assertEqual(svc.repo.get(inc.id).custom_fields["phishing_sender"], "x@evil.example")  # but it is kept


class ApiFieldsTest(unittest.TestCase):
    def setUp(self):
        self.svc, self.clock, _ = service_with_fields()
        self.client = TestClient(create_api(service=self.svc, clock=self.clock))
        self.auth = {"Authorization": "Bearer " + create_key(self.svc.repo, "w", can_write=True, now=NOW)}

    def declare(self, custom_fields, severity="sev1"):
        return self.client.post("/api/v1/incidents", headers=self.auth, json={
            "name": "n", "type": "security", "severity": severity, "lead": "U0LEAD",
            "next_update_at": (NOW + timedelta(hours=1)).isoformat(), "custom_fields": custom_fields})

    def test_config_lists_fields(self):
        body = self.client.get("/api/v1/config", headers=self.auth).json()
        f = next(x for x in body["custom_fields"] if x["slug"] == "attack_vector")
        self.assertEqual(f["show_when"], {"incident_types": ["security"], "severities": ["sev1", "sev2"]})

    def test_declare_update_resolve_with_fields(self):
        r = self.declare({"affected_systems": ["ERP"], "attack_vector": "Insider", "users_affected": 5})
        self.assertEqual(r.status_code, 201, r.text)
        self.assertEqual(r.json()["incident"]["custom_fields"],
                         {"affected_systems": ["ERP"], "attack_vector": "Insider", "users_affected": 5})
        r = self.client.post("/api/v1/incidents/1/updates", headers=self.auth, json={
            "next_update_at": (NOW + timedelta(hours=2)).isoformat(), "custom_fields": {"users_affected": None}})
        self.assertEqual(r.json()["incident"]["custom_fields"], {"affected_systems": ["ERP"], "attack_vector": "Insider"})
        r = self.client.post("/api/v1/incidents/1/resolve", headers=self.auth, json={"resolution": "x"})
        self.assertEqual(r.status_code, 422)
        self.assertEqual(r.json()["detail"]["custom_fields"], {"root_cause": "Root cause is required"})
        r = self.client.post("/api/v1/incidents/1/resolve", headers=self.auth,
                             json={"custom_fields": {"root_cause": "Insider misuse"}})
        self.assertEqual(r.json()["incident"]["custom_fields"]["root_cause"], "Insider misuse")

    def test_declare_errors(self):
        r = self.declare({})
        self.assertEqual(r.json()["detail"]["custom_fields"], {"affected_systems": "Affected systems is required"})
        r = self.declare({"affected_systems": ["VPN"], "attack_vector": "Phishing"}, severity="sev4")
        self.assertIn("attack_vector", r.json()["detail"]["custom_fields"])
        r = self.declare({"affected_systems": ["VPN"], "users_affected": "lots", "nope": 1})
        self.assertEqual(set(r.json()["detail"]["custom_fields"]), {"users_affected", "nope"})


if __name__ == "__main__":
    unittest.main()
