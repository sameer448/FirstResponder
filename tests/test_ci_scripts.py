"""The helper scripts shipped for GitLab CI in examples/config-as-code/ci/."""

import importlib.util
import io
import json
import tempfile
import threading
import unittest
from contextlib import redirect_stdout
from http.server import BaseHTTPRequestHandler, HTTPServer
from pathlib import Path

import yaml

CI = Path(__file__).resolve().parents[1] / "examples" / "config-as-code"


def load(name):
    spec = importlib.util.spec_from_file_location(name, CI / "ci" / f"{name}.py")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


notes_mod = load("post_impact_note")
render_mod = load("render_task_definition")


class FakeGitLab(BaseHTTPRequestHandler):
    notes: list = []
    calls: list = []

    def log_message(self, *args):
        pass

    def reply(self, data, status=200):
        body = json.dumps(data).encode()
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def do_GET(self):
        self.calls.append(("GET", self.path, self.headers.get("PRIVATE-TOKEN")))
        self.reply(self.notes if "page=1&" in self.path else [])

    def body(self):
        return json.loads(self.rfile.read(int(self.headers["Content-Length"])))

    def do_POST(self):
        self.calls.append(("POST", self.path, self.body()["body"]))
        self.reply({"id": 99}, 201)

    def do_PUT(self):
        self.calls.append(("PUT", self.path, self.body()["body"]))
        self.reply({"id": 7})


class ImpactNoteTest(unittest.TestCase):
    def setUp(self):
        FakeGitLab.notes, FakeGitLab.calls = [], []
        self.server = HTTPServer(("127.0.0.1", 0), FakeGitLab)
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.tmp = tempfile.TemporaryDirectory()
        self.file = Path(self.tmp.name) / "impact.md"
        self.file.write_text("### FirstResponder: what this change does\n", encoding="utf-8")
        self.env = {"FIRSTRESPONDER_GITLAB_TOKEN": "glpat-test", "CI_MERGE_REQUEST_IID": "12",
                    "CI_PROJECT_ID": "345", "CI_API_V4_URL": f"http://127.0.0.1:{self.server.server_port}/api/v4"}

    def tearDown(self):
        self.server.shutdown()
        self.server.server_close()
        self.tmp.cleanup()

    def run_it(self, env):
        with redirect_stdout(io.StringIO()) as out:
            self.assertEqual(notes_mod.main(["x", str(self.file)], env=env), 0)
        return out.getvalue()

    def test_posts_a_new_comment_with_the_marker(self):
        self.run_it(self.env)
        method, path, body = FakeGitLab.calls[-1]
        self.assertEqual((method, path), ("POST", "/api/v4/projects/345/merge_requests/12/notes"))
        self.assertTrue(body.startswith(notes_mod.MARKER))
        self.assertEqual(FakeGitLab.calls[0][2], "glpat-test")

    def test_updates_its_own_comment(self):
        FakeGitLab.notes = [{"id": 5, "body": "LGTM", "system": False},
                            {"id": 7, "body": notes_mod.MARKER + "\nold", "system": False}]
        self.run_it(self.env)
        self.assertEqual(FakeGitLab.calls[-1][:2], ("PUT", "/api/v4/projects/345/merge_requests/12/notes/7"))

    def test_without_a_token_it_prints_and_calls_nothing(self):
        out = self.run_it({k: v for k, v in self.env.items() if k != "FIRSTRESPONDER_GITLAB_TOKEN"})
        self.assertIn("what this change does", out)
        self.assertEqual(FakeGitLab.calls, [])


class RenderTaskDefinitionTest(unittest.TestCase):
    CURRENT = {"taskDefinitionArn": "arn:aws:ecs:us-east-1:111122223333:task-definition/fr:4", "revision": 4,
               "status": "ACTIVE", "family": "fr", "compatibilities": ["FARGATE"], "registeredAt": "2026-12-01",
               "requiresAttributes": [], "cpu": "512",
               "containerDefinitions": [{"name": "firstresponder", "image": "old:1"},
                                        {"name": "sidecar", "image": "sidecar:2"}]}

    def test_replaces_only_that_image_and_drops_read_only_fields(self):
        out = render_mod.render(self.CURRENT, "firstresponder", "new:2")
        self.assertEqual([c["image"] for c in out["containerDefinitions"]], ["new:2", "sidecar:2"])
        for key in ("taskDefinitionArn", "revision", "status", "compatibilities", "registeredAt"):
            self.assertNotIn(key, out)
        self.assertEqual(out["family"], "fr")
        self.assertEqual(self.CURRENT["containerDefinitions"][0]["image"], "old:1")   # input untouched

    def test_unknown_container_fails(self):
        with self.assertRaises(SystemExit):
            render_mod.render(self.CURRENT, "nope", "new:2")


class GitLabPipelineTest(unittest.TestCase):
    def setUp(self):
        self.ci = yaml.safe_load((CI / "gitlab-ci.yml").read_text(encoding="utf-8"))

    def test_deploys_only_from_the_default_branch_and_production_is_manual(self):
        for job in ("staging-ssh", "production-ssh", "build-ecs", "staging-ecs", "production-ecs"):
            rule = self.ci[job]["rules"][0]["if"]
            self.assertIn("$CI_COMMIT_BRANCH == $CI_DEFAULT_BRANCH", rule, job)
            self.assertIn("$DEPLOY_TARGET ==", rule, job)
        for job in ("production-ssh", "production-ecs"):
            self.assertEqual(self.ci[job]["rules"][0]["when"], "manual")
            self.assertFalse(self.ci[job]["rules"][0]["allow_failure"])
            self.assertIn("staging", " ".join(self.ci[job]["needs"]))

    def test_every_change_is_validated(self):
        script = " ".join(self.ci["validate"]["script"])
        for step in ("yamllint --strict", "workflows check", "workflows test"):
            self.assertIn(step, script)
        self.assertNotIn("rules", self.ci["validate"])   # runs in every pipeline


if __name__ == "__main__":
    unittest.main()
