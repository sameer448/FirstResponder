"""Apply settings while FirstResponder is running.

The web UI saves firstresponder.yaml and workflow files, then calls
Runtime.apply_config / reload_workflows. Every check runs before anything
changes, so a bad save leaves the running bot exactly as it was."""

from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Mapping

from .config import Config, ConfigError
from .workflows import WorkflowError, load_workflows

log = logging.getLogger(__name__)

# Settings that are read once at start-up.
RESTART_KEYS = {
    "slash_command": "the slash command (also change it in the Slack app)",
    "api": "the API/web server address",
    "web.enabled": "turning the web UI on or off",
}


class Runtime:
    def __init__(self, *, config_path: Path, service, engine=None, bus=None, dispatcher=None,
                 env: Mapping[str, str] | None = None, zoom_factory=None, audit=None):
        self.config_path = Path(config_path)
        self.service = service
        self.engine = engine
        self.bus = bus
        self.dispatcher = dispatcher
        self.env = os.environ if env is None else env
        self.zoom_factory = zoom_factory  # (account_id, client_id, secret) -> client
        self.audit = audit
        self.started_with = service.config
        self._dispatcher_running = bool(dispatcher and getattr(dispatcher, "targets", None))

    @property
    def config(self) -> Config:
        return self.service.config

    @property
    def repo(self):
        return self.service.repo

    def workflows_dir(self, config: Config | None = None) -> Path:
        return self.config_path.resolve().parent / (config or self.config).workflows_dir

    # ---- checks ------------------------------------------------------------------

    def webhook_targets(self, config: Config) -> dict[str, tuple[str, str]]:
        missing = [w.secret_env for w in config.webhooks if not self.env.get(w.secret_env)]
        if missing:
            raise ConfigError(f"Set {', '.join(sorted(set(missing)))} in .env (the webhook signing secret) "
                              "and restart FirstResponder before adding this webhook")
        return {w.name: (w.url, self.env[w.secret_env]) for w in config.webhooks}

    def check(self, config: Config, workflows_dir: Path | None = None):
        """Everything that must hold before config can be applied. Returns (targets, workflows)."""
        targets = self.webhook_targets(config)
        if config.zoom.enabled and self.service.zoom is None:
            missing = [k for k in ("ZOOM_ACCOUNT_ID", "ZOOM_CLIENT_ID", "ZOOM_CLIENT_SECRET") if not self.env.get(k)]
            if missing:
                raise ConfigError(f"Zoom needs {', '.join(missing)} in .env before it can be turned on")
        try:
            workflows = load_workflows(workflows_dir or self.workflows_dir(config), config)
        except WorkflowError as exc:
            raise ConfigError(f"The workflows would no longer be valid with this change: {exc}") from None
        from .wftest import strict_problems

        problems = strict_problems(workflows, config)
        if problems:
            raise ConfigError("A workflow template refers to something that does not exist: " + problems[0]
                              + (f" (and {len(problems) - 1} more)" if len(problems) > 1 else ""))
        return targets, workflows

    def restart_needed(self, config: Config) -> list[str]:
        old = self.started_with
        out = []
        if config.slash_command != old.slash_command:
            out.append(RESTART_KEYS["slash_command"])
        if (config.api.host, config.api.port) != (old.api.host, old.api.port):
            out.append(RESTART_KEYS["api"])
        if config.web.enabled != old.web.enabled or config.api.enabled != old.api.enabled:
            out.append(RESTART_KEYS["web.enabled"])
        if config.web.sso and not self.env.get(config.web.sso.client_secret_env):
            out.append(f"single sign-on after setting {config.web.sso.client_secret_env} in .env")
        return out

    # ---- apply ---------------------------------------------------------------------

    def apply_config(self, config: Config) -> list[str]:
        """Swap in a validated config. Returns notes for the person who saved it."""
        targets, workflows = self.check(config)
        self.service.config = config
        if self.bus is not None:
            self.bus.config = config
            self.bus.webhook_routes = config.webhook_routes
        if self.dispatcher is not None:
            self.dispatcher.targets = targets
            self.dispatcher.private = {w.name for w in config.webhooks if w.allow_private_network}
            if targets and not self._dispatcher_running:
                self.dispatcher.start()
                self._dispatcher_running = True
        if config.zoom.enabled and self.service.zoom is None and self.zoom_factory:
            self.service.zoom = self.zoom_factory(self.env["ZOOM_ACCOUNT_ID"], self.env["ZOOM_CLIENT_ID"],
                                                  self.env["ZOOM_CLIENT_SECRET"])
        if self.engine is not None:
            self.engine.workflows = tuple(workflows)
        if self.audit is not None and hasattr(self.audit, "repo"):
            self.audit.file = self.config_path.resolve().parent / config.audit.file if config.audit.file else None
            self.audit.log_views = config.audit.log_views
        log.info("Settings applied (%d workflow(s))", len(workflows))
        return [f"Restart FirstResponder to apply {item}." for item in self.restart_needed(config)]

    def reload_workflows(self) -> int:
        _, workflows = self.check(self.config)
        if self.engine is not None:
            self.engine.workflows = tuple(workflows)
        return len(workflows)
