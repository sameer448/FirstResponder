"""FirstResponder command line.

    python -m firstresponder                       run (Slack bot, webhooks, and the API if enabled)
    python -m firstresponder migrate               bring the database schema up to date
    python -m firstresponder apikey create NAME [--write]
    python -m firstresponder apikey list
    python -m firstresponder apikey revoke NAME
    python -m firstresponder workflows check
    python -m firstresponder workflows dry-run WORKFLOW_ID --incident N [--trigger EVENT]

Slack uses Socket Mode: FirstResponder connects out to Slack, so it needs no
public URL. Reads KEY=VALUE lines from .env in the current folder; variables
already set in the environment win."""

from __future__ import annotations

import argparse
import logging
import os
import sys
from datetime import datetime, timezone
from pathlib import Path


def load_dotenv(path: Path) -> None:
    if not path.is_file():
        return
    # utf-8-sig: Windows editors and PowerShell often add a byte-order mark.
    for line in path.read_text(encoding="utf-8-sig").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, value = line.split("=", 1)
        value = value.strip().strip('"').strip("'")
        if value:
            os.environ.setdefault(key.strip(), value)


def _require(name: str) -> str:
    value = os.environ.get(name)
    if not value:
        sys.exit(f"Missing {name}. Set it in .env (see .env.example).")
    return value


def _repo():
    from .db import Repository

    return Repository(os.environ.get("DATABASE_URL", "sqlite:///firstresponder.db"))


def _config_path() -> Path:
    return Path(os.environ.get("FIRSTRESPONDER_CONFIG", "firstresponder.yaml"))


def _config():
    from .config import ConfigError, load_config

    try:
        return load_config(str(_config_path()))
    except ConfigError as exc:
        sys.exit(f"{_config_path()}: {exc}")


def _workflows(config):
    from .workflows import WorkflowError, load_workflows

    directory = _config_path().resolve().parent / config.workflows_dir
    try:
        return directory, load_workflows(directory, config)
    except WorkflowError as exc:
        sys.exit(f"Workflow error: {exc}")


def cmd_workflows(args) -> None:
    import json

    config = _config()
    directory, workflows = _workflows(config)
    if args.action == "check":
        if not workflows:
            print(f"No workflows in {directory}")
        for w in workflows:
            state = "enabled " if w.enabled else "disabled"
            print(f"{state} {w.id:<32} {', '.join(w.triggers):<45} {len(w.steps)} step(s)  [{w.source}]")
        print(f"\n{len(workflows)} workflow(s) valid.")
        return

    from .events import incident_dict
    from .service import IncidentService
    from .workflows import WorkflowEngine

    wf = next((w for w in workflows if w.id == args.workflow), None)
    if wf is None:
        sys.exit(f"No workflow called {args.workflow!r} in {directory}")
    repo = _repo()
    inc = repo.get(args.incident)
    if inc is None:
        sys.exit(f"No incident {args.incident}")
    service = IncidentService(config=config, repo=repo, slack=None)
    engine = WorkflowEngine(workflows=workflows, service=service, session=object(), submit=lambda *a: None)
    result = engine.dry_run(wf, incident_dict(inc, config, repo.roles(inc.id)), args.trigger or wf.triggers[0])
    print(json.dumps(result, indent=2, default=str))


def cmd_apikey(args) -> None:
    from .apikeys import ApiKeyError, create_key

    repo, now = _repo(), datetime.now(timezone.utc)
    if args.action == "create":
        try:
            token = create_key(repo, args.name, can_write=args.write, now=now)
        except ApiKeyError as exc:
            sys.exit(str(exc))
        access = "read and write" if args.write else "read-only"
        print(f"Created {access} API key {args.name!r}. Copy it now; it is not shown again:\n\n{token}\n")
    elif args.action == "list":
        for k in repo.api_keys():
            state = f"revoked {k.revoked_at:%Y-%m-%d}" if k.revoked_at else "active"
            used = f"{k.last_used_at:%Y-%m-%d %H:%M}" if k.last_used_at else "never"
            print(f"{k.name:<24} {'write' if k.can_write else 'read':<5} fr_{k.prefix}...  {state:<18} last used {used}")
    elif args.action == "revoke":
        if not repo.revoke_api_key(args.name, now):
            sys.exit(f"No active key called {args.name!r}")
        print(f"Revoked {args.name!r}.")


def cmd_run(_args) -> None:
    from slack_bolt import App
    from slack_bolt.adapter.socket_mode import SocketModeHandler

    from .events import EventBus
    from .service import IncidentService
    from .slack_app import build_app
    from .webhooks import WebhookDispatcher
    from .workflows import WorkflowEngine
    from .zoom import ZoomClient

    log = logging.getLogger("firstresponder")
    config, repo = _config(), _repo()
    workflow_dir, workflows = _workflows(config)
    targets = {w.name: (w.url, _require(w.secret_env)) for w in config.webhooks}
    bolt = App(token=_require("SLACK_BOT_TOKEN"))
    bot_user_id = bolt.client.auth_test()["user_id"]
    zoom = None
    if config.zoom.enabled:
        zoom = ZoomClient(_require("ZOOM_ACCOUNT_ID"), _require("ZOOM_CLIENT_ID"), _require("ZOOM_CLIENT_SECRET"))
    bus = EventBus(repo, config, webhook_routes=config.webhook_routes)
    service = IncidentService(config=config, repo=repo, slack=bolt.client, bot_user_id=bot_user_id, zoom=zoom,
                              events=bus)
    engine = WorkflowEngine(workflows=workflows, service=service)
    bus.subscribe(engine.on_event)
    enabled = [w.id for w in workflows if w.enabled]
    log.info("Loaded %d workflow(s) from %s%s", len(workflows), workflow_dir,
             f": {', '.join(enabled)}" if enabled else "")
    build_app(bolt=bolt, config=config, service=service, engine=engine)

    dispatcher = WebhookDispatcher(repo, targets)
    if targets:
        dispatcher.start()
        log.info("Sending events to %d webhook(s): %s", len(targets), ", ".join(targets))

    handler = SocketModeHandler(bolt, _require("SLACK_APP_TOKEN"))
    log.info("FirstResponder is running; try %s in Slack", config.slash_command)
    if not config.api.enabled:
        handler.start()
        return

    import uvicorn

    from .api import create_api

    handler.connect()
    log.info("API listening on http://%s:%d (docs at /docs)", config.api.host, config.api.port)
    try:
        uvicorn.run(create_api(service=service, engine=engine), host=config.api.host, port=config.api.port,
                    log_level="warning")
    finally:
        dispatcher.stop()
        handler.close()


def main(argv: list[str] | None = None) -> None:
    load_dotenv(Path(".env"))
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("alembic").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(prog="python -m firstresponder")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("run", help="run FirstResponder (the default)")
    sub.add_parser("migrate", help="bring the database schema up to date")
    key = sub.add_parser("apikey", help="manage REST API keys")
    key_sub = key.add_subparsers(dest="action", required=True)
    create = key_sub.add_parser("create")
    create.add_argument("name")
    create.add_argument("--write", action="store_true", help="allow declaring and changing incidents")
    key_sub.add_parser("list")
    revoke = key_sub.add_parser("revoke")
    revoke.add_argument("name")
    wf = sub.add_parser("workflows", help="check or dry-run workflows")
    wf_sub = wf.add_subparsers(dest="action", required=True)
    wf_sub.add_parser("check", help="validate every workflow file and list them")
    dry = wf_sub.add_parser("dry-run", help="show what a workflow would do for an incident, without doing it")
    dry.add_argument("workflow")
    dry.add_argument("--incident", type=int, required=True)
    dry.add_argument("--trigger", help="event type to pretend triggered it (default: its first trigger)")
    args = parser.parse_args(argv)

    if args.command == "apikey":
        cmd_apikey(args)
    elif args.command == "workflows":
        cmd_workflows(args)
    elif args.command == "migrate":
        _repo()
        print("Database schema is up to date.")
    else:
        cmd_run(args)


if __name__ == "__main__":
    main()
