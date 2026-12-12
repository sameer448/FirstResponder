"""managed_by: git makes firstresponder.yaml and the workflows read-only in the web console."""

import unittest

from firstresponder.config import ConfigError, load_config, parse_config

from tests import test_web

CONFIG_YAML, WORKFLOW = test_web.CONFIG_YAML, test_web.WORKFLOW

MANAGED = """
managed_by:
  source: git
  repository: https://github.com/example/firstresponder-config
  branch: main
"""


class ManagedByConfigTest(unittest.TestCase):
    def base(self):
        import yaml
        return yaml.safe_load(CONFIG_YAML)

    def test_default_is_web(self):
        cfg = parse_config(self.base())
        self.assertFalse(cfg.managed_by.git)
        self.assertEqual(cfg.managed_by.source, "web")

    def test_git(self):
        data = self.base()
        data["managed_by"] = {"source": "git", "repository": "https://github.com/example/cfg"}
        cfg = parse_config(data)
        self.assertTrue(cfg.managed_by.git)
        self.assertEqual(cfg.managed_by.branch, "main")
        self.assertIn("https://github.com/example/cfg", cfg.managed_by.message)

    def test_bad_values(self):
        for bad in ({"source": "svn"}, {"source": "git", "repository": "git@github.com:x/y"},
                    {"source": "git", "owner": "me"}, "git"):
            data = self.base()
            data["managed_by"] = bad
            with self.assertRaises(ConfigError, msg=str(bad)):
                parse_config(data)


class ManagedByWebTest(unittest.TestCase):
    # Borrow the web test fixture and helpers without re-running its tests.
    setUp_web = test_web.WebTest.setUp
    tearDown = test_web.WebTest.tearDown
    login = test_web.WebTest.login
    csrf = test_web.WebTest.csrf
    post = test_web.WebTest.post
    follow = test_web.WebTest.follow

    def setUp(self):
        self.setUp_web()
        text = CONFIG_YAML + MANAGED
        self.config_path.write_text(text, encoding="utf-8")
        self.runtime.apply_config(load_config(str(self.config_path)))
        self.assertTrue(self.svc.config.managed_by.git)
        self.login()

    def unchanged(self):
        self.assertEqual(self.config_path.read_text(encoding="utf-8"), CONFIG_YAML + MANAGED)
        self.assertEqual((self.config_path.parent / "workflows" / "tag.yaml").read_text(encoding="utf-8"), WORKFLOW)

    def test_store_refuses_every_write(self):
        for call in (lambda: self.store.save_text(CONFIG_YAML, "admin", "x"),
                     lambda: self.store.edit(lambda doc: doc.update({"update_overdue_minutes": 5}), "admin", "x"),
                     lambda: self.store.save_workflow("new.yaml", WORKFLOW.replace("tag-vector", "n"), "admin"),
                     lambda: self.store.delete_workflow("tag.yaml", "admin"),
                     lambda: self.store.set_workflow_enabled("tag.yaml", "tag-vector", False, "admin")):
            with self.assertRaises(ConfigError) as ctx:
                call()
            self.assertIn("managed in git", str(ctx.exception).lower())
        self.unchanged()

    def test_pages_show_read_only(self):
        for path in ("/settings/general", "/settings/catalog", "/settings/fields", "/settings/webhooks",
                     "/settings/alerts", "/settings/yaml", "/settings/history", "/settings/workflows"):
            r = self.client.get(path)
            self.assertEqual(r.status_code, 200, path)
            self.assertIn("Managed in git", r.text, path)
            self.assertIn('<fieldset class="ro" disabled>', r.text, path)
            self.assertIn("https://github.com/example/firstresponder-config", r.text, path)

    def test_workflow_editor_keeps_check_and_dry_run_but_not_save(self):
        r = self.client.get("/settings/workflows/tag.yaml")
        self.assertEqual(r.status_code, 200)
        self.assertNotIn('value="save"', r.text)
        self.assertIn("Managed in git", r.text)
        page = "/settings/workflows/tag.yaml"
        r = self.post(page, {"text": WORKFLOW, "do": "test", "incident": str(self.inc.id)}, page)
        self.assertEqual(r.status_code, 200)
        self.assertIn("Dry run", r.text)
        r = self.post(page, {"text": WORKFLOW.replace("Phishing", "Malware"), "do": "save"}, page)
        self.assertEqual(r.status_code, 400)
        self.assertIn("managed in git", r.text.lower())
        self.unchanged()

    def test_posts_are_refused(self):
        self.post("/settings/yaml", {"text": CONFIG_YAML}, "/settings/yaml")
        self.post("/settings/workflows/tag.yaml/delete", {}, "/settings/workflows")
        self.post("/settings/workflows/tag.yaml/toggle", {"id": "tag-vector", "enabled": "0"}, "/settings/workflows")
        self.unchanged()
        self.assertEqual([w.id for w in self.engine.workflows], ["tag-vector"])
        self.assertTrue(self.engine.workflows[0].enabled)

    def test_users_and_api_keys_stay_editable(self):
        r = self.client.get("/settings/users")
        self.assertEqual(r.status_code, 200)
        self.assertIn("change through a pull request", r.text)       # the SSO card is read-only
        self.assertEqual(r.text.count("<fieldset"), 1)               # only that card
        r = self.client.get("/settings/apikeys")
        self.assertNotIn("<fieldset", r.text)

    def test_api_reports_it(self):
        from firstresponder.apikeys import create_key
        key = create_key(self.svc.repo, "ro", can_write=False, now=test_web.NOW)
        r = self.client.get("/api/v1/config", headers={"Authorization": "Bearer " + key})
        self.assertEqual(r.status_code, 200)
        self.assertEqual(r.json()["managed_by"],
                         {"source": "git", "repository": "https://github.com/example/firstresponder-config"})

if __name__ == "__main__":
    unittest.main()
