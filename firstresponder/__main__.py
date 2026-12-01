"""FirstResponder command line.

    python -m firstresponder                       run (Slack bot, webhooks, and the API if enabled)
    python -m firstresponder migrate               bring the database schema up to date
    python -m firstresponder apikey create NAME [--write]
    python -m firstresponder apikey list
    python -m firstresponder apikey revoke NAME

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


def _config():
    from .config import load_config

    return load_config(os.environ.get("FIRSTRESPONDER_CONFIG", "firstresponder.yaml"))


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
    from .zoom import ZoomClient

    log = logging.getLogger("firstresponder")
    config, repo = _config(), _repo()
    targets = {w.name: (w.url, _require(w.secret_env)) for w in config.webhooks}
    bolt = App(token=_require("SLACK_BOT_TOKEN"))
    bot_user_id = bolt.client.auth_test()["user_id"]
    zoom = None
    if config.zoom.enabled:
        zoom = ZoomClient(_require("ZOOM_ACCOUNT_ID"), _require("ZOOM_CLIENT_ID"), _require("ZOOM_CLIENT_SECRET"))
    bus = EventBus(repo, config, webhook_routes=config.webhook_routes)
    service = IncidentService(config=config, repo=repo, slack=bolt.client, bot_user_id=bot_user_id, zoom=zoom,
                              events=bus)
    build_app(bolt=bolt, config=config, service=service)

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
        uvicorn.run(create_api(service=service), host=config.api.host, port=config.api.port, log_level="warning")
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
    args = parser.parse_args(argv)

    if args.command == "apikey":
        cmd_apikey(args)
    elif args.command == "migrate":
        _repo()
        print("Database schema is up to date.")
    else:
        cmd_run(args)


if __name__ == "__main__":
    main()
