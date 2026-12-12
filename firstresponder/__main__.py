"""FirstResponder command line.

    python -m firstresponder setup [--pack general|security]   guided first run (Slack app, tokens, starter settings)
    python -m firstresponder doctor                check the settings, Slack, the database and the web UI
    python -m firstresponder                       run (Slack bot, webhooks, and the API if enabled)
    python -m firstresponder migrate               bring the database schema up to date
    python -m firstresponder apikey create NAME [--write] [--private]
    python -m firstresponder apikey list
    python -m firstresponder apikey revoke NAME
    python -m firstresponder workflows check [--require-secrets] [--no-strict]
    python -m firstresponder workflows test [PATH ...]          (default: workflow-tests/ next to the config)
    python -m firstresponder workflows impact --base BASE_CONFIG [--tests PATH ...]
    python -m firstresponder workflows dry-run WORKFLOW_ID --incident N [--trigger EVENT]
    python -m firstresponder user create NAME [--role admin|responder|viewer] [--generate]
    python -m firstresponder user list
    python -m firstresponder user passwd NAME [--generate]
    python -m firstresponder user disable NAME | enable NAME

Slack uses Socket Mode: FirstResponder connects out to Slack, so it needs no
public URL. Reads KEY=VALUE lines from .env in the current folder and from .env
next to the settings file; variables already set in the environment win."""

from __future__ import annotations

import argparse
import logging
import os
import sys

if sys.version_info < (3, 12):
    sys.exit("FirstResponder needs Python 3.12 or newer; this is " + sys.version.split()[0]
             + " (" + sys.executable + ").\n"
             "Create its environment and run it from there:\n"
             "  py -3.12 -m venv .venv            (python3.12 -m venv .venv on macOS/Linux)\n"
             "  .venv\\Scripts\\python -m pip install -r requirements.txt\n"
             "  .venv\\Scripts\\python -m firstresponder")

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
        hint = ("Run `python -m firstresponder setup` to connect Slack."
                if name.startswith("SLACK_") else "Set it in .env next to the settings file.")
        sys.exit(f"Missing {name}. {hint}")
    return value


def _repo():
    from .db import Repository
    from .onboarding import default_database_url

    return Repository(os.environ.get("DATABASE_URL") or default_database_url())


def _config_path() -> Path:
    return Path(os.environ.get("FIRSTRESPONDER_CONFIG", "firstresponder.yaml"))


def _config():
    from .config import ConfigError, load_config

    try:
        return load_config(str(_config_path()))
    except ConfigError as exc:
        sys.exit(f"{_config_path()}: {exc}")


def _audit_file(config):
    return _config_path().resolve().parent / config.audit.file if config.audit.file else None


def _workflows(config):
    from .workflows import WorkflowError, load_workflows

    directory = _config_path().resolve().parent / config.workflows_dir
    try:
        return directory, load_workflows(directory, config)
    except WorkflowError as exc:
        sys.exit(f"Workflow error: {exc}")


def _tests_paths(args) -> list[Path]:
    if getattr(args, "paths", None):
        return [Path(p) for p in args.paths]
    if getattr(args, "tests", None):
        return [Path(p) for p in args.tests]
    default = _config_path().resolve().parent / "workflow-tests"
    return [default] if default.exists() else []


def cmd_workflows(args) -> None:
    import json

    if args.action == "impact":
        from .wftest import impact_markdown

        print(impact_markdown(Path(args.base), _config_path(), _tests_paths(args)))
        return
    config = _config()
    directory, workflows = _workflows(config)
    if args.action == "test":
        from .workflows import WorkflowError
        from .wftest import load_scenarios, run_tests

        paths = _tests_paths(args)
        try:
            scenarios = load_scenarios(paths)
        except WorkflowError as exc:
            sys.exit(f"Workflow test error: {exc}")
        if not scenarios:
            print("No workflow tests found (add scenario files to workflow-tests/).")
            return
        results = run_tests(scenarios, workflows, config)
        for scenario, problems in results:
            print(f"{'PASS' if not problems else 'FAIL'}  {scenario.name}  [{scenario.source}]")
            for p in problems:
                print(f"      - {p}")
        failed = sum(1 for _, p in results if p)
        print(f"\n{len(results) - failed} of {len(results)} scenario(s) pass.")
        if failed:
            sys.exit(1)
        return
    if args.action == "check":
        if not workflows:
            print(f"No workflows in {directory}")
        for w in workflows:
            state = "enabled " if w.enabled else "disabled"
            print(f"{state} {w.id:<32} {', '.join(w.triggers):<45} {len(w.steps)} step(s)  [{w.source}]")
        if not args.no_strict:
            from .wftest import strict_problems

            problems = strict_problems(workflows, config)
            if problems:
                sys.exit("Templates refer to things that do not exist:\n" + "\n".join(f"  {p}" for p in problems))
        print(f"\n{len(workflows)} workflow(s) valid.")
        if args.require_secrets:
            missing = {name: where for name, where in required_secrets(config, workflows).items()
                       if not os.environ.get(name)}
            if missing:
                sys.exit("Missing environment variables (set them where FirstResponder runs, e.g. .env):\n"
                         + "\n".join(f"  {name}  (used by {where})" for name, where in sorted(missing.items())))
            print("All referenced secrets are set.")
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


from .onboarding import required_secrets  # noqa: E402  (kept importable from here)


def cmd_apikey(args) -> None:
    from .apikeys import ApiKeyError, create_key

    repo, now = _repo(), datetime.now(timezone.utc)
    if args.action == "create":
        try:
            token = create_key(repo, args.name, can_write=args.write, now=now, can_read_private=args.private)
        except ApiKeyError as exc:
            sys.exit(str(exc))
        access = ("read and write" if args.write else "read-only") + (", private incidents" if args.private else "")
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


def _ask_password(username: str, generate: bool) -> tuple[str, bool]:
    import getpass
    import secrets

    if generate:
        return secrets.token_urlsafe(15), True
    first = getpass.getpass(f"Password for {username} (at least 12 characters): ")
    if getpass.getpass("Again: ") != first:
        sys.exit("The passwords did not match.")
    return first, False


def cmd_user(args) -> None:
    from .web import auth

    repo, now = _repo(), datetime.now(timezone.utc)
    if args.action == "list":
        for u in repo.users():
            state = "disabled" if u.disabled else "active"
            last = f"{u.last_login_at:%Y-%m-%d %H:%M}" if u.last_login_at else "never"
            print(f"{u.username:<24} {u.role:<10} {state:<9} last sign-in {last}")
        if not repo.users():
            print("No web UI users. Create one: python -m firstresponder user create admin --role admin")
        return
    name = args.name.strip().lower()
    if args.action == "create":
        password, generated = _ask_password(name, args.generate)
        try:
            auth.create_user(repo, name, password, args.role, now=now)
        except auth.AuthError as exc:
            sys.exit(str(exc))
        print(f"Created {args.role} {name}." + (f" Password (shown once): {password}" if generated else ""))
        return
    user = repo.user_by_name(name)
    if user is None:
        sys.exit(f"No user called {name}")
    if args.action == "passwd":
        password, generated = _ask_password(name, args.generate)
        try:
            auth.set_password(repo, user, password)
        except auth.AuthError as exc:
            sys.exit(str(exc))
        print(f"Password changed; {name} was signed out everywhere."
              + (f" New password (shown once): {password}" if generated else ""))
    elif args.action in ("disable", "enable"):
        repo.update_user(user.id, disabled=args.action == "disable")
        if args.action == "disable":
            repo.delete_sessions(user_id=user.id)
        print(f"{name} is {args.action}d.")


def _setup_in_browser() -> None:
    """No Slack tokens yet: serve the setup wizard until it is finished, then
    carry on starting FirstResponder with what it wrote."""
    from .onboarding import in_docker
    from .web.setup_wizard import serve_setup

    serve_setup(_config_path(), docker=in_docker())
    load_dotenv(_config_path().resolve().parent / ".env")


def cmd_run(_args) -> None:
    if not (os.environ.get("SLACK_BOT_TOKEN") and os.environ.get("SLACK_APP_TOKEN")):
        _setup_in_browser()

    from slack_bolt import App
    from slack_bolt.adapter.socket_mode import SocketModeHandler

    from .events import EventBus
    from .service import IncidentService
    from .slack_app import build_app
    from .webhooks import WebhookDispatcher
    from .workflows import WorkflowEngine
    from .zoom import ZoomClient

    log = logging.getLogger("firstresponder")
    _require("SLACK_BOT_TOKEN"), _require("SLACK_APP_TOKEN")
    if not _config_path().exists():  # tokens but no settings (e.g. set in the environment): start from the starter
        from .onboarding import install_starter, in_docker

        for line in install_starter("general", _config_path(), docker=in_docker()):
            log.info("No settings yet: %s. `python -m firstresponder setup` offers the security starter too.", line)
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
    from .ai import Assistant
    from .retros import RetroFlow

    from .customforms import FormsFlow

    service.retros = RetroFlow(service)
    service.forms = FormsFlow(service)
    from .runbooks import RunbookFlow

    service.runbooks = RunbookFlow(service)
    service.assistant = Assistant(lambda: service.config.ai, env=os.environ, people=service.retros.name)
    service.retros.assistant = service.assistant
    if config.ai.enabled:
        log.info("AI assistance: %s %s (%s)", config.ai.provider, config.ai.model, ", ".join(config.ai.features))
    from .audit import Audit
    from .scheduler import Scheduler

    audit = Audit(repo, file=_audit_file(config), log_views=config.audit.log_views)
    scheduler = Scheduler(service, engine)
    scheduler.start()
    engine.start()  # workflow workers: run queued runs, resume interrupted ones
    enabled = [w.id for w in workflows if w.enabled]
    log.info("Loaded %d workflow(s) from %s%s", len(workflows), workflow_dir,
             f": {', '.join(enabled)}" if enabled else "")
    build_app(bolt=bolt, config=config, service=service, engine=engine)

    dispatcher = WebhookDispatcher(repo, targets,
                                   private={w.name for w in config.webhooks if w.allow_private_network})
    if targets:
        dispatcher.start()
        log.info("Sending events to %d webhook(s): %s", len(targets), ", ".join(targets))

    handler = SocketModeHandler(bolt, _require("SLACK_APP_TOKEN"))
    if config.alert_sources and not config.api.enabled:
        log.warning("alert_sources are set up, but alerts arrive through the API, which is turned off")
    log.info("FirstResponder is running; try %s in Slack", config.slash_command)
    if not (config.api.enabled or config.web.enabled):
        handler.start()
        return

    import uvicorn
    from fastapi import FastAPI

    from . import __version__
    from .api import create_api
    from .runtime import Runtime
    from .settings_store import SettingsStore

    app = FastAPI(title="FirstResponder API", version=__version__,
                  docs_url="/docs" if config.api.enabled else None, redoc_url=None,
                  openapi_url="/openapi.json" if config.api.enabled else None)
    if config.api.enabled:
        create_api(service=service, engine=engine, app=app, audit=audit)
    else:
        app.add_api_route("/healthz", lambda: {"ok": True}, include_in_schema=False)
    base = f"http://{config.api.host}:{config.api.port}"
    if config.web.enabled:
        from .web import mount_web

        runtime = Runtime(config_path=_config_path(), service=service, engine=engine, bus=bus, dispatcher=dispatcher,
                          zoom_factory=ZoomClient, audit=audit)
        mount_web(app, runtime=runtime, store=SettingsStore(runtime), audit=audit)
        if config.web.sso:
            log.info("Single sign-on: %s (callback %s/auth/callback)", config.web.sso.issuer, config.web.public_url)
        if not repo.users():
            log.warning("No web UI users yet. Create one: python -m firstresponder user create admin --role admin")
        log.info("Web UI at %s", config.web.public_url or base)
    if config.api.enabled:
        log.info("API at %s/api/v1 (docs at %s/docs)", base, base)
    handler.connect()
    try:
        uvicorn.run(app, host=config.api.host, port=config.api.port, log_level="warning")
    finally:
        scheduler.stop()
        engine.stop()
        dispatcher.stop()
        handler.close()


def cmd_setup(args) -> None:
    import getpass

    from slack_sdk import WebClient

    from .onboarding import SetupOptions, run_setup

    opts = SetupOptions(config_path=_config_path(), pack=args.pack, bot_token=args.bot_token,
                        app_token=args.app_token, email=args.email, timezone=args.timezone,
                        postgres=args.postgres, force=args.force, interactive=not args.yes)
    code = run_setup(opts, ask=input, ask_secret=getpass.getpass, out=print,
                     client_factory=lambda token: WebClient(token=token))
    sys.exit(code)


def cmd_doctor(_args) -> None:
    from slack_sdk import WebClient

    from .onboarding import run_doctor

    sys.exit(run_doctor(_config_path(), client_factory=lambda token: WebClient(token=token), out=print))


def main(argv: list[str] | None = None) -> None:
    try:
        import slack_bolt  # noqa: F401
        import sqlalchemy  # noqa: F401
    except ImportError as exc:
        sys.exit(f"A package FirstResponder needs is missing ({exc.name}). Install them with\n"
                 f"  {sys.executable} -m pip install -r requirements.txt\n"
                 "or run FirstResponder with the Python of its environment (.venv\\Scripts\\python).")
    load_dotenv(Path(".env"))
    load_dotenv(_config_path().resolve().parent / ".env")
    logging.basicConfig(level=os.environ.get("LOG_LEVEL", "INFO"),
                        format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    logging.getLogger("alembic").setLevel(logging.WARNING)
    parser = argparse.ArgumentParser(prog="python -m firstresponder")
    sub = parser.add_subparsers(dest="command")
    sub.add_parser("run", help="run FirstResponder (the default)")
    sub.add_parser("migrate", help="bring the database schema up to date")
    st = sub.add_parser("setup", help="set up in the terminal (or just run FirstResponder: it opens a setup "
                                      "page in your browser)")
    st.add_argument("--pack", choices=("general", "security"), help="starter settings (asked if left out)")
    st.add_argument("--bot-token", help="Slack bot token xoxb-... (default: SLACK_BOT_TOKEN, or asked)")
    st.add_argument("--app-token", help="Slack app-level token xapp-... (default: SLACK_APP_TOKEN, or asked)")
    st.add_argument("--email", help="your Slack email: welcome message and web UI account")
    st.add_argument("--timezone", help="IANA time zone for channel names, e.g. Europe/Berlin")
    st.add_argument("--postgres", action="store_true", help="use the Postgres container (docker-compose.postgres.yml)")
    st.add_argument("--force", action="store_true", help="replace an existing settings file with the starter")
    st.add_argument("--yes", action="store_true", help="ask nothing; use the options given and the defaults")
    sub.add_parser("doctor", help="check the settings, Slack, the database and the web UI")
    key = sub.add_parser("apikey", help="manage REST API keys")
    key_sub = key.add_subparsers(dest="action", required=True)
    create = key_sub.add_parser("create")
    create.add_argument("name")
    create.add_argument("--write", action="store_true", help="allow declaring and changing incidents, and alerts")
    create.add_argument("--private", action="store_true", help="allow seeing private incidents")
    key_sub.add_parser("list")
    revoke = key_sub.add_parser("revoke")
    revoke.add_argument("name")
    wf = sub.add_parser("workflows", help="check or dry-run workflows")
    wf_sub = wf.add_subparsers(dest="action", required=True)
    check = wf_sub.add_parser("check", help="validate the settings and every workflow file, and list them")
    check.add_argument("--require-secrets", action="store_true",
                       help="also fail if an environment variable the settings or workflows refer to is not set")
    check.add_argument("--no-strict", action="store_true",
                       help="skip filling templates with a sample incident to catch misspelled variables")
    test = wf_sub.add_parser("test", help="run workflow test scenarios (nothing is sent)")
    test.add_argument("paths", nargs="*", help="scenario files or folders (default: workflow-tests/)")
    imp = wf_sub.add_parser("impact", help="markdown report of what changed compared with another checkout")
    imp.add_argument("--base", required=True, help="the base checkout's firstresponder.yaml")
    imp.add_argument("--tests", nargs="*", help="scenario files or folders (default: workflow-tests/)")
    dry = wf_sub.add_parser("dry-run", help="show what a workflow would do for an incident, without doing it")
    dry.add_argument("workflow")
    dry.add_argument("--incident", type=int, required=True)
    dry.add_argument("--trigger", help="event type to pretend triggered it (default: its first trigger)")
    usr = sub.add_parser("user", help="manage web UI accounts")
    usr_sub = usr.add_subparsers(dest="action", required=True)
    u_create = usr_sub.add_parser("create")
    u_create.add_argument("name")
    u_create.add_argument("--role", default="responder", choices=("admin", "responder", "viewer"))
    u_create.add_argument("--generate", action="store_true", help="generate a password and print it once")
    usr_sub.add_parser("list")
    u_pw = usr_sub.add_parser("passwd")
    u_pw.add_argument("name")
    u_pw.add_argument("--generate", action="store_true")
    for verb in ("disable", "enable"):
        usr_sub.add_parser(verb).add_argument("name")
    args = parser.parse_args(argv)

    if args.command == "setup":
        cmd_setup(args)
    elif args.command == "doctor":
        cmd_doctor(args)
    elif args.command == "user":
        cmd_user(args)
    elif args.command == "apikey":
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
