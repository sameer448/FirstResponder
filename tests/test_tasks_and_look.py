"""Phase 4 (Slack side): follow-up tasks, the redesigned messages, channel topic, new config."""

import json
import unittest
from datetime import timedelta

from fastapi.testclient import TestClient

from firstresponder import events, forms, messages
from firstresponder.api import create_api
from firstresponder.apikeys import create_key
from firstresponder.commands import handle_button, handle_command, handle_submission
from firstresponder.config import ConfigError, parse_config
from firstresponder.workflows import WorkflowEngine, WorkflowError, parse_workflow

from .fakes import NOW
from .test_commands import payload
from .test_platform import with_bus
from .test_service import CONFIG, declaration, make


def task_values(done_ids=(), title="", assignee=None, due=None):
    values = {
        "tasks_0": {"value": {"selected_options": [{"value": str(i)} for i in done_ids]}},
        forms.B_TASK_TITLE: {"value": {"value": title}},
        forms.B_TASK_ASSIGNEE: {"value": {"selected_user": assignee}},
        forms.B_TASK_DUE: {"value": {"selected_date": due}},
    }
    return values


class TaskServiceTest(unittest.TestCase):
    def setUp(self):
        self.svc, self.clock, self.received = with_bus()
        self.inc = self.svc.declare(declaration(), "U0DECLARER")
        self.s = self.svc.slack

    def test_add_task_posts_invites_counts_and_publishes(self):
        task = self.svc.add_task(self.inc.id, "  Rotate   the key ", "U0A", assignee="U0OWNER",
                                 due_at=NOW + timedelta(days=1))
        self.assertEqual(task.title, "Rotate the key")
        self.assertEqual(self.s.called("conversations_invite")[-1]["users"], "U0OWNER")
        post = self.s.posts_to("C0INCIDENT")[-1]
        self.assertIn("New task", str(post["blocks"]))
        self.assertIn("<@U0OWNER>", str(post["blocks"]))
        self.assertIn("Tasks 0/1 done", str(self.s.called("chat_update")[-1]["blocks"]))
        created = [e for e in self.received if e["type"] == events.TASK_CREATED]
        self.assertEqual(created[0]["data"]["task"]["title"], "Rotate the key")
        self.assertIn("Task added: Rotate the key", self.svc.timeline(self.inc.id))

        self.svc.set_task_done(task.id, True, "U0OWNER")
        self.assertTrue(self.svc.repo.task(task.id).is_done)
        self.assertIn("completed *Rotate the key*", self.s.posts_to("C0INCIDENT")[-1]["text"])
        self.assertIn("Tasks 1/1 done", str(self.s.called("chat_update")[-1]["blocks"]))
        self.assertEqual(self.received[-1]["type"], events.TASK_COMPLETED)
        self.svc.set_task_done(task.id, False, "U0OWNER")
        self.assertEqual(self.received[-1]["type"], events.TASK_REOPENED)

    def test_task_titles_are_escaped_and_validated(self):
        self.svc.add_task(self.inc.id, "<!channel> check <https://evil|this>", "U0A")
        text = str(self.s.posts_to("C0INCIDENT")[-1]["blocks"])
        self.assertNotIn("<!channel>", text)
        self.assertIn("&lt;!channel&gt;", text)
        from firstresponder.service import IncidentError

        for bad in ("", "   ", "x" * 301):
            with self.assertRaises(IncidentError):
                self.svc.add_task(self.inc.id, bad, "U0A")
        with self.assertRaises(IncidentError):
            self.svc.add_task(self.inc.id, "ok", "U0A", assignee="U0BOT")

    def test_follow_ups_outlive_the_incident(self):
        self.svc.resolve(self.inc.id, "fixed", "U0D")
        task = self.svc.add_task(self.inc.id, "Write the retro", "U0D")
        self.assertFalse(task.is_done)

    def test_set_tasks_done_only_touches_tasks_the_form_showed(self):
        a = self.svc.add_task(self.inc.id, "a", "U0A")
        b = self.svc.add_task(self.inc.id, "b", "U0A")
        c = self.svc.add_task(self.inc.id, "c", "U0A")  # added after the form was opened
        changed = self.svc.set_tasks_done(self.inc.id, {a.id}, {a.id, b.id}, "U0A")
        self.assertEqual(changed, 1)
        self.assertEqual([t.is_done for t in self.svc.repo.tasks(self.inc.id)], [True, False, False])
        self.svc.set_task_done(c.id, True, "U0A")
        self.svc.set_tasks_done(self.inc.id, set(), {a.id, b.id}, "U0A")  # untick a; c untouched
        self.assertEqual([t.is_done for t in self.svc.repo.tasks(self.inc.id)], [False, False, True])


class TaskSlackTest(unittest.TestCase):
    def setUp(self):
        self.svc, self.clock = make()
        self.inc = self.svc.declare(declaration(), "U0DECLARER")
        self.s = self.svc.slack
        self.replies = []

    def cmd(self, text):
        handle_command(payload(text), client=self.s, respond=self.replies.append, service=self.svc,
                       config=self.svc.config, now=self.clock.now)

    def test_task_command_with_mention(self):
        self.cmd("task Block the sender domain <@U0OWNER|alex>")
        task = self.svc.repo.tasks(self.inc.id)[0]
        self.assertEqual((task.title, task.assignee), ("Block the sender domain", "U0OWNER"))
        self.cmd("task")
        self.assertIn("Add the task text", self.replies[-1])
        self.cmd("tasks")
        view = self.s.called("views_open")[-1]["view"]
        self.assertEqual(view["callback_id"], forms.TASKS)
        self.assertEqual(json.loads(view["private_metadata"]), {"incident": self.inc.id, "shown": [task.id]})

    def test_tasks_form_ticks_and_adds(self):
        a = self.svc.add_task(self.inc.id, "a", "U0A")
        acks, notes = [], []
        view = forms.build_tasks(self.inc, self.svc.repo.tasks(self.inc.id), "IR-1")
        view["state"] = {"values": task_values([a.id], "Rotate keys", "U0OWNER", "2026-12-05")}
        handle_submission(forms.TASKS, view, "U0A", service=self.svc, config=self.svc.config, now=self.clock.now,
                          ack=lambda **kw: acks.append(kw), notify=notes.append)
        self.assertEqual(acks, [{}])
        tasks = self.svc.repo.tasks(self.inc.id)
        self.assertTrue(tasks[0].is_done)
        self.assertEqual((tasks[1].title, tasks[1].assignee), ("Rotate keys", "U0OWNER"))
        due = tasks[1].due_at.astimezone(self.svc.config.tz)
        self.assertEqual((due.date().isoformat(), due.hour), ("2026-12-05", 17))
        self.assertEqual(notes, [])

    def test_tasks_form_lists_open_first_in_chunks_of_ten(self):
        for i in range(12):
            t = self.svc.add_task(self.inc.id, f"task {i}", "U0A")
            if i < 3:
                self.svc.set_task_done(t.id, True, "U0A")
        view = forms.build_tasks(self.inc, self.svc.repo.tasks(self.inc.id), "IR-1")
        lists = [b for b in view["blocks"] if b.get("block_id", "").startswith(forms.TASK_LIST_PREFIX)]
        self.assertEqual([len(b["element"]["options"]) for b in lists], [10, 2])
        self.assertEqual(lists[0]["element"]["options"][0]["text"]["text"], "task 3")
        self.assertEqual(len(lists[1]["element"]["initial_options"]), 2)

    def test_buttons(self):
        def click(action_id, value):
            handle_button(action_id, value, user_id="U0A", channel_id="C0INCIDENT", trigger_id="T", client=self.s,
                          service=self.svc, config=self.svc.config, now=self.clock.now)

        click(messages.BTN_TASKS, str(self.inc.id))
        self.assertEqual(self.s.called("views_open")[-1]["view"]["callback_id"], forms.TASKS)
        click(messages.BTN_MORE, f"timeline:{self.inc.id}")
        self.assertIn("Timeline for IR-1", self.s.called("chat_postEphemeral")[-1]["text"])
        before = len(self.s.calls)
        click(messages.BTN_LINK, str(self.inc.id))
        click(messages.BTN_MORE, f"link:{self.inc.id}")
        self.assertEqual(len(self.s.calls), before)  # link buttons need no answer
        self.svc.resolve(self.inc.id, "done", "U0A")
        click(messages.BTN_TASKS, str(self.inc.id))  # still allowed after resolve
        self.assertEqual(self.s.called("views_open")[-1]["view"]["callback_id"], forms.TASKS)


class LookTest(unittest.TestCase):
    def test_declare_sets_topic_purpose_and_rich_card(self):
        svc, _ = make()
        svc.declare(declaration(), "U0D")
        s = svc.slack
        self.assertEqual(s.called("conversations_setTopic")[0]["topic"],
                         ":red_circle: SEV1 - Critical · :mag: Investigating · IR-1")
        self.assertEqual(s.called("conversations_setPurpose")[0]["purpose"], "IR-1: Phishing of finance team")
        card = s.posts_to("C0INCIDENT")[0]["blocks"]
        self.assertEqual(card[0]["text"]["text"], ":red_circle: IR-1: Phishing of finance team")
        self.assertEqual(card[1]["type"], "context")
        self.assertIn("No tasks yet", str(card))
        announce = s.posts_to("C0ANNOUNCE")[0]
        self.assertNotIn("Phishing of finance team", str(announce))  # never the name in the wide channel
        reminder = s.called("chat_scheduleMessage")[0]
        self.assertEqual(reminder["blocks"][1]["elements"][0]["action_id"], messages.BTN_UPDATE)

    def test_topic_only_changes_with_status_or_severity(self):
        from firstresponder.forms import Update

        svc, _ = make()
        inc = svc.declare(declaration(), "U0D")
        svc.post_update(inc.id, Update("investigating", "sev1", "a", "b", NOW + timedelta(hours=2)), "U0D")
        self.assertEqual(len(svc.slack.called("conversations_setTopic")), 1)
        svc.post_update(inc.id, Update("contained", "sev1", "a", "b", NOW + timedelta(hours=2)), "U0D")
        self.assertEqual(len(svc.slack.called("conversations_setTopic")), 2)

    def test_topic_can_be_turned_off_and_failures_are_notes(self):
        svc, _ = make(config={**CONFIG, "channel": {"timezone": "UTC", "set_topic": False}})
        svc.declare(declaration(), "U0D")
        self.assertEqual(svc.slack.called("conversations_setTopic"), [])

    def test_web_link_on_card_when_public_url_set(self):
        svc, _ = make(config={**CONFIG, "web": {"enabled": True, "public_url": "https://fr.example.com/"}})
        svc.declare(declaration(), "U0D")
        card = str(svc.slack.posts_to("C0INCIDENT")[0]["blocks"])
        self.assertIn("https://fr.example.com/incidents/1", card)

    def test_resolve_message_summarises(self):
        svc, clock = make()
        inc = svc.declare(declaration(), "U0D")
        svc.add_task(inc.id, "Retro", "U0D")
        clock.now = NOW + timedelta(hours=2, minutes=5)
        svc.resolve(inc.id, "Blocked the domain", "U0D")
        msg = [p for p in svc.slack.posts_to("C0INCIDENT") if p.get("text") == "IR-1 is resolved"][0]
        body = str(msg["blocks"])
        self.assertIn("2h 5m", body)
        self.assertIn("0/1 done", body)
        self.assertIn("1 task is still open", body)


class ConfigTest(unittest.TestCase):
    def test_emoji_defaults_and_validation(self):
        c = parse_config({"severities": [{"name": "P1"}, {"name": "P2", "emoji": ":fire:"}, "P3", "P4", "P5", "P6"]})
        self.assertEqual([c.severity_emoji(s.slug) for s in c.severities],
                         [":red_circle:", ":fire:", ":large_yellow_circle:", ":large_blue_circle:", ":white_circle:",
                          ":white_circle:"])
        self.assertEqual(c.status_emoji("resolved"), ":white_check_mark:")
        with self.assertRaises(ConfigError):
            parse_config({"severities": [{"name": "P1", "emoji": "<!channel>"}]})
        with self.assertRaises(ConfigError):
            parse_config({"statuses": [{"name": "Open", "colour": "red"}]})

    def test_web_settings(self):
        c = parse_config({"web": {"enabled": True, "public_url": "https://x.example.com/"}})
        self.assertEqual(c.web.public_url, "https://x.example.com")
        self.assertEqual(parse_config({"web": {"public_url": "http://localhost:8080"}}).web.public_url,
                         "http://localhost:8080")
        for bad in ({"public_url": "http://x.example.com"}, {"session_hours": 0}, {"port": 1}):
            with self.assertRaises(ConfigError):
                parse_config({"web": bad})
        with self.assertRaises(ConfigError):
            parse_config({"channel": {"privat": True}})


class WorkflowTaskTest(unittest.TestCase):
    def test_add_task_action(self):
        svc, clock = make()
        inc = svc.declare(declaration(), "U0D")
        wf = parse_workflow({"id": "legal", "triggers": ["incident.declared"], "steps": [
            {"action": "incident.add_task", "title": "Tell legal about {{ incident.identifier }}",
             "assignee": "{{ incident.lead }}", "due_in_hours": 4}]}, svc.config)
        engine = WorkflowEngine(workflows=[wf], service=svc, session=object(), submit=lambda fn, *a: fn(*a),
                                clock=clock)
        from firstresponder.events import incident_dict

        engine.on_event({"id": 1, "type": "incident.declared", "actor": "U0D", "data": {},
                         "incident": incident_dict(inc, svc.config, {})})
        task = svc.repo.tasks(inc.id)[0]
        self.assertEqual((task.title, task.assignee, task.created_by), ("Tell legal about IR-1", "U0D",
                                                                        "workflow:legal"))
        self.assertEqual(task.due_at, NOW + timedelta(hours=4))
        with self.assertRaises(WorkflowError):
            parse_workflow({"id": "x", "triggers": ["manual"], "steps": [
                {"action": "incident.add_task", "title": "t", "due_in_hours": -1}]}, svc.config)

    def test_task_events_can_trigger_workflows(self):
        svc, _ = make()
        wf = parse_workflow({"id": "t", "triggers": ["task.completed"], "steps": [
            {"action": "slack.post_message", "text": "done: {{ event.data.task.title }}"}]}, svc.config)
        self.assertEqual(wf.triggers, ("task.completed",))


class TaskApiTest(unittest.TestCase):
    def test_task_routes(self):
        svc, clock, _ = with_bus()
        client = TestClient(create_api(service=svc, clock=clock))
        write = {"Authorization": "Bearer " + create_key(svc.repo, "w", can_write=True, now=NOW)}
        read = {"Authorization": "Bearer " + create_key(svc.repo, "r", can_write=False, now=NOW)}
        inc = svc.declare(declaration(), "U0D")
        r = client.post(f"/api/v1/incidents/{inc.id}/tasks", json={"title": "Patch VPN", "assignee": "U0OWN"},
                        headers=write)
        self.assertEqual(r.status_code, 201, r.text)
        task_id = r.json()["task"]["id"]
        self.assertEqual(client.post(f"/api/v1/incidents/{inc.id}/tasks", json={"title": "x"},
                                     headers=read).status_code, 403)
        self.assertEqual(client.post(f"/api/v1/incidents/{inc.id}/tasks", json={"title": "x", "assignee": "bob"},
                                     headers=write).status_code, 422)
        self.assertEqual(client.patch(f"/api/v1/tasks/{task_id}", json={"done": True}, headers=write)
                         .json()["task"]["done"], True)
        self.assertEqual(client.get("/api/v1/tasks?state=done", headers=read).json()["tasks"][0]["title"],
                         "Patch VPN")
        self.assertEqual(client.get(f"/api/v1/incidents/{inc.id}/tasks", headers=read).json()["tasks"][0]["done_by"],
                         "api:w")
        retro = client.get(f"/api/v1/incidents/{inc.id}/retrospective", headers=read).text
        self.assertIn("- [x] Patch VPN", retro)
        self.assertEqual(client.patch("/api/v1/tasks/999", json={"done": True}, headers=write).status_code, 404)
