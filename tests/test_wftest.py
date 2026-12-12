"""Strict template checks, workflow test scenarios and the pull-request impact report."""

import contextlib
import io
import os
import tempfile
import textwrap
import unittest
from pathlib import Path
from unittest import mock

from firstresponder.__main__ import main
from firstresponder.config import ConfigError, parse_config
from firstresponder.workflows import WorkflowError, parse_workflow
from firstresponder.wftest import (COMMENT_MARKER, impact_markdown, load_scenarios, run_tests, strict_problems)

SETTINGS = {
    "incident_types": {"security": {}, "data_breach": {}},
    "custom_fields": [{"slug": "systems", "name": "Systems", "type": "multi_select", "options": ["Email", "Customer data"]}],
}


def wf(raw, config):
    return parse_workflow(raw, config, "test.yaml")


class StrictTemplateTest(unittest.TestCase):
    def setUp(self):
        self.config = parse_config(SETTINGS)

    def check(self, text, triggers=("incident.declared",)):
        return strict_problems([wf({"id": "w", "triggers": list(triggers),
                                    "steps": [{"action": "incident.add_note", "text": text}]}, self.config)], self.config)

    def test_typos_and_missing_event_data_are_found(self):
        self.assertEqual(self.check("{{ incident.name }} {{ incident.custom_fields.systems | join(', ') }}"), [])
        self.assertIn("has no attribute 'nmae'", self.check("{{ incident.nmae }}")[0])
        self.assertIn("no attribute 'sytems'", self.check("{{ incident.custom_fields.sytems }}")[0])
        problems = self.check("Now {{ event.data.to }}", triggers=("incident.declared", "incident.severity_changed"))
        self.assertEqual(len(problems), 1)
        self.assertIn("triggered by incident.declared", problems[0])  # fine for severity_changed, not for declared
        self.assertEqual(self.check("{{ event.data.to | default('n/a') }}"), [])
        self.assertEqual(self.check("{% if event.data.to is defined %}{{ event.data.to }}{% endif %}"), [])
        self.assertEqual(self.check("{{ event.data.task.title }}", triggers=("task.completed",)), [])
        self.assertEqual(self.check("{{ event.data.minutes_late }}", triggers=("incident.update_overdue",)), [])

    def test_console_saves_are_refused_too(self):
        from firstresponder.db import Repository
        from firstresponder.runtime import Runtime
        from firstresponder.service import IncidentService
        from firstresponder.settings_store import SettingsStore

        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "firstresponder.yaml").write_text("incident_types: {security: {}}\n", encoding="utf-8")
            (root / "workflows").mkdir()
            svc = IncidentService(config=parse_config({"incident_types": {"security": {}}}), repo=Repository(), slack=None)
            store = SettingsStore(Runtime(config_path=root / "firstresponder.yaml", service=svc, env={}))
            bad = "id: x\ntriggers: [incident.declared]\nsteps:\n  - {action: incident.add_note, text: '{{ incident.nmae }}'}\n"
            with self.assertRaises(ConfigError) as caught:
                store.save_workflow("x.yaml", bad, "web:admin")
            self.assertIn("nmae", str(caught.exception))
            self.assertFalse((root / "workflows" / "x.yaml").exists())


WORKFLOWS = {
    "escalate.yaml": """\
        id: escalate
        triggers: [incident.declared, incident.severity_changed]
        when:
          rules:
            - {field: incident.type, is: security}
            - {field: incident.severity, is: sev1}
        steps:
          - {action: slack.post_message, text: "SEV1 {{ incident.identifier }}"}
          - {action: incident.add_task, title: "Brief the CISO"}
        """,
    "legal.yaml": """\
        id: legal
        triggers: [incident.declared]
        when:
          rules: [{field: incident.custom_fields.systems, contains_any: [Customer data]}]
        steps:
          - {action: incident.add_note, text: "Legal informed"}
        """,
    "manual.yaml": """\
        id: brief
        triggers: [manual]
        steps:
          - {action: incident.add_note, text: "Briefed by {{ event.actor }}"}
        """,
}

SCENARIOS = """\
scenarios:
  - name: sev1 security escalates
    event: incident.declared
    incident: {type: security, severity: sev1}
    expect:
      runs: [escalate]
      steps:
        escalate: {count: 2, actions: [slack.post_message, incident.add_task], text_contains: [SEV1 IR-1, Brief the CISO]}
  - name: customer data in a breach
    event: incident.declared
    incident: {type: data_breach, severity: sev2, custom_fields: {systems: [Customer data]}}
    expect: {runs: [legal]}
  - name: manual brief
    event: manual
    actor: U0BOSS1234
    expect: {includes: [brief], steps: {brief: {text_contains: "Briefed by U0BOSS1234"}}}
"""


def write_tree(root: Path, workflows: dict, scenarios: str = SCENARIOS, settings: str | None = None):
    root.mkdir(parents=True, exist_ok=True)
    (root / "firstresponder.yaml").write_text(settings or textwrap.dedent("""\
        incident_types: {security: {}, data_breach: {}}
        custom_fields:
          - {slug: systems, name: Systems, type: multi_select, options: [Email, Customer data]}
        """), encoding="utf-8")
    (root / "workflows").mkdir(exist_ok=True)
    for name, text in workflows.items():
        (root / "workflows" / name).write_text(textwrap.dedent(text), encoding="utf-8")
    (root / "workflow-tests").mkdir(exist_ok=True)
    (root / "workflow-tests" / "main.yaml").write_text(scenarios, encoding="utf-8")
    return root / "firstresponder.yaml"


def run_cli(config_path: Path, *argv) -> tuple[int, str]:
    out = io.StringIO()
    with mock.patch.dict(os.environ, {"FIRSTRESPONDER_CONFIG": str(config_path)}), contextlib.redirect_stdout(out):
        try:
            main(list(argv))
            code = 0
        except SystemExit as exc:
            code = exc.code if isinstance(exc.code, int) else 1
            out.write(str(exc.code))
    return code, out.getvalue()


class ScenarioTest(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.root = Path(self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_passing_suite(self):
        config = write_tree(self.root / "head", WORKFLOWS)
        code, out = run_cli(config, "workflows", "test")
        self.assertEqual(code, 0, out)
        self.assertIn("3 of 3 scenario(s) pass", out)

    def test_a_change_that_breaks_behaviour_fails(self):
        changed = dict(WORKFLOWS)
        changed["escalate.yaml"] = WORKFLOWS["escalate.yaml"].replace("is: sev1}", "is: [sev1, sev2]}").replace(
            "Brief the CISO", "Brief the CTO")
        changed["legal.yaml"] = WORKFLOWS["legal.yaml"].replace("id: legal", "id: legal-review")
        extra = SCENARIOS + textwrap.indent(textwrap.dedent("""\
            - name: sev2 security does not escalate
              event: incident.declared
              incident: {type: security, severity: sev2}
              expect: {excludes: [escalate]}
            """), "  ")
        config = write_tree(self.root / "head", changed, extra)
        code, out = run_cli(config, "workflows", "test")
        self.assertEqual(code, 1)
        self.assertIn("FAIL  sev1 security escalates", out)
        self.assertIn("no step contains 'Brief the CISO'", out)
        self.assertIn("there is no workflow 'legal' (renamed or removed?)", out)
        self.assertIn("legal-review ran, but the scenario does not expect it", out)
        self.assertIn("escalate ran, but it should not", out)

    def test_scenario_errors(self):
        config = parse_config(SETTINGS)
        with tempfile.TemporaryDirectory() as tmp:
            p = Path(tmp) / "s.yaml"
            for text, message in (("event: nope\nexpect: {runs: []}", "event must be one of"),
                                  ("event: incident.declared", "expect needs"),
                                  ("event: incident.declared\nexpect: {runs: []}\nincidnet: {}", "unknown keys")):
                p.write_text(text, encoding="utf-8")
                with self.assertRaises(WorkflowError, msg=text) as caught:
                    load_scenarios([p])
                self.assertIn(message, str(caught.exception))
            p.write_text("- event: incident.declared\n  incident: {type: security, severity: sev9}\n  expect: {runs: []}\n"
                         "---\n- event: incident.declared\n  actor: workflow:other\n  expect: {runs: []}\n",
                         encoding="utf-8")
            results = run_tests(load_scenarios([p]), [], config)
        self.assertIn("severity 'sev9' is not one of the severities", results[0][1][0])
        self.assertEqual(results[1][1], [])  # workflow-made changes start nothing

    def test_check_command_reports_template_typos(self):
        broken = dict(WORKFLOWS)
        broken["manual.yaml"] = WORKFLOWS["manual.yaml"].replace("event.actor", "event.actr")
        config = write_tree(self.root / "head", broken)
        code, out = run_cli(config, "workflows", "check")
        self.assertEqual(code, 1)
        self.assertIn("'dict object' has no attribute 'actr'", out)
        self.assertEqual(run_cli(config, "workflows", "check", "--no-strict")[0], 0)

    def test_impact_report(self):
        base = write_tree(self.root / "base", WORKFLOWS)
        changed = {k: v for k, v in WORKFLOWS.items() if k != "manual.yaml"}
        changed["escalate.yaml"] = WORKFLOWS["escalate.yaml"].replace("is: sev1}", "is: [sev1, sev2]}")
        changed["new.yaml"] = "id: new-one\ntriggers: [incident.resolved]\nsteps:\n  - {action: incident.add_note, text: x}\n"
        head = write_tree(self.root / "head", changed, SCENARIOS + textwrap.indent(textwrap.dedent("""\
            - name: sev2 security
              event: incident.declared
              incident: {type: security, severity: sev2}
              expect: {excludes: [escalate]}
            """), "  "))
        report = impact_markdown(base, head, [self.root / "head" / "workflow-tests"])
        self.assertTrue(report.startswith(COMMENT_MARKER))
        self.assertIn("| `brief` | **removed** | |", report)
        self.assertIn("| `escalate` | changed: conditions |", report)
        self.assertIn("| `new-one` | added | incident.resolved |", report)
        self.assertIn("| sev2 security | now runs `escalate` |", report)
        self.assertIn(":x:", report)  # the scenarios that now fail are listed
        code, out = run_cli(head, "workflows", "impact", "--base", str(base))
        self.assertEqual(code, 0)
        self.assertIn("now runs `escalate`", out)
        # an invalid change says so plainly
        (self.root / "head" / "workflows" / "new.yaml").write_text("id: new-one\ntriggers: [nope]\n", encoding="utf-8")
        self.assertIn("not valid", impact_markdown(base, head, []))
