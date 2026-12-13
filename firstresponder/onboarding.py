"""First run: a starter setup that works as soon as it is installed.

    python -m firstresponder setup     guided setup: Slack app, tokens, starter settings, first admin
    python -m firstresponder doctor    checks the settings, Slack, the database and the web UI

The starter packs (starter/general, starter/security) are complete settings and
workflows that need no edits: no placeholder links, no made-up Slack IDs, and
nothing that pages anyone or calls an outside service until it is set up.

Slack is reached through client_factory(token) -> a slack_sdk WebClient (or a
fake in tests), so all of this runs offline in tests.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import stat
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable
from urllib.parse import quote

STARTER_DIR = Path(__file__).resolve().parent / "starter"
PACKS = ("general", "security")
MANIFEST = Path(__file__).resolve().parent.parent / "slack_manifest.yaml"

REQUIRED_SCOPES = ("commands", "chat:write", "groups:write", "groups:read", "bookmarks:write", "pins:write",
                   "users:read")
OPTIONAL_SCOPES = {
    "users:read.email": "inviting people by email address",
    "channels:manage": "public incident channels (channel.private: false)",
    "usergroups:read": "inviting Slack user groups (paid Slack plans)",
}
_EMAIL = re.compile(r"^[^@\s]+@[^@\s]+\.[^@\s]+$")


def in_docker(env=os.environ) -> bool:
    return env.get("FIRSTRESPONDER_IN_DOCKER") == "1"


def default_database_url(env=os.environ) -> str:
    """SQLite next to the process, or in the /data volume inside Docker."""
    return "sqlite:////data/firstresponder.db" if in_docker(env) else "sqlite:///firstresponder.db"


# ---- Slack app ---------------------------------------------------------------------------------

def manifest_link(manifest: Path = MANIFEST) -> str:
    """A link that opens "create an app" in Slack with the manifest filled in."""
    import yaml

    data = yaml.safe_load(manifest.read_text(encoding="utf-8"))
    return "https://api.slack.com/apps?new_app=1&manifest_json=" + quote(json.dumps(data, separators=(",", ":")))


@dataclass
class SlackCheck:
    ok: bool = False
    team: str = ""
    bot_user: str = ""
    missing: list[str] = field(default_factory=list)
    optional_missing: dict[str, str] = field(default_factory=dict)
    problems: list[str] = field(default_factory=list)


def _slack_error(exc) -> str:
    response = getattr(exc, "response", None)
    try:
        return str(response.get("error") or exc)
    except Exception:
        return str(exc) or type(exc).__name__


def check_slack(bot_token: str, app_token: str, client_factory: Callable) -> SlackCheck:
    """Check both tokens with Slack: the bot token works and has the scopes
    FirstResponder needs; the app-level token can open a Socket Mode connection."""
    result = SlackCheck()
    if not (bot_token or "").startswith("xoxb-"):
        result.problems.append("The bot token should start with xoxb- (OAuth & Permissions → Bot User OAuth Token).")
    if not (app_token or "").startswith("xapp-"):
        result.problems.append("The app-level token should start with xapp- (Basic Information → App-Level Tokens, "
                               "scope connections:write).")
    if result.problems:
        return result
    try:
        auth = client_factory(bot_token).auth_test()
        result.team, result.bot_user = str(auth.get("team") or ""), str(auth.get("user_id") or "")
        headers = getattr(auth, "headers", None) or {}
        granted = {s.strip() for s in str(headers.get("x-oauth-scopes") or headers.get("X-OAuth-Scopes") or "").split(",")
                   if s.strip()}
        if granted:
            result.missing = [s for s in REQUIRED_SCOPES if s not in granted]
            result.optional_missing = {s: why for s, why in OPTIONAL_SCOPES.items() if s not in granted}
        if result.missing:
            result.problems.append(f"The bot token lacks {', '.join(result.missing)}. Create the app from "
                                   "slack_manifest.yaml (or add the scopes), then reinstall it to the workspace.")
    except Exception as exc:
        result.problems.append(f"Slack refused the bot token ({_slack_error(exc)}).")
    try:
        client_factory(None).apps_connections_open(app_token=app_token)
    except Exception as exc:
        result.problems.append(f"Slack refused the app-level token ({_slack_error(exc)}); it needs the "
                               "connections:write scope, and Socket Mode must be on.")
    result.ok = not result.problems
    return result


# ---- files ---------------------------------------------------------------------------------------

def update_env(path: Path, values: dict[str, str]) -> None:
    """Set keys in a .env file, keeping every other line. Readable by the owner only."""
    lines = path.read_text(encoding="utf-8-sig").splitlines() if path.is_file() else [
        "# FirstResponder secrets. Never commit this file.", ""]
    done = set()
    for i, line in enumerate(lines):
        key = line.split("=", 1)[0].strip()
        if "=" in line and not line.lstrip().startswith("#") and key in values:
            lines[i] = f"{key}={values[key]}"
            done.add(key)
    lines += [f"{k}={v}" for k, v in values.items() if k not in done]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    try:
        os.chmod(path, stat.S_IRUSR | stat.S_IWUSR)
    except OSError:  # pragma: no cover - Windows keeps its own ACLs
        pass


def starter_types(pack: str) -> list[tuple[str, str]]:
    """(slug, name) of the incident types a starter pack defines, in order."""
    import yaml

    from .naming import slugify

    raw = yaml.safe_load((STARTER_DIR / pack / "firstresponder.yaml").read_text(encoding="utf-8"))
    return [(slugify(str(key)), str(value.get("name") or key)) for key, value in raw["incident_types"].items()]


def starter_text(pack: str, *, timezone: str = "", invites: dict | None = None, port: int | None = None,
                 host: str | None = None) -> str:
    """A starter pack's settings file, with the given time zone, invitees per
    incident type (slug -> people), and web address. Comments are kept."""
    import io

    from ruamel.yaml import YAML

    from .naming import slugify

    if pack not in PACKS:
        raise ValueError(f"pack must be one of {', '.join(PACKS)}")
    yaml = YAML()
    yaml.preserve_quotes = True
    yaml.width = 120
    doc = yaml.load((STARTER_DIR / pack / "firstresponder.yaml").read_text(encoding="utf-8"))
    if timezone:
        doc["channel"]["timezone"] = timezone
    for key, itype in doc["incident_types"].items():
        chosen = (invites or {}).get(slugify(str(key)))
        if chosen:
            itype["invite_users"] = list(dict.fromkeys(chosen))
    if host:
        doc["api"]["host"] = host
    if port:
        doc["api"]["port"] = int(port)
    out = io.StringIO()
    yaml.dump(doc, out)
    return out.getvalue()


def starter_workflows(pack: str) -> dict[str, str]:
    """file name -> text of a starter pack's workflow files."""
    return {p.name: p.read_text(encoding="utf-8") for p in sorted((STARTER_DIR / pack / "workflows").glob("*.yaml"))}


def install_starter(pack: str, config_path: Path, *, timezone: str = "", invites: dict | None = None,
                    port: int | None = None, docker: bool = False, force: bool = False) -> list[str]:
    """Write the starter settings and workflows. invites: incident type slug ->
    the people invited to that kind of incident (Slack IDs or emails). Never
    overwrites a file unless force (the settings file only); returns what it did."""
    if pack not in PACKS:
        raise ValueError(f"pack must be one of {', '.join(PACKS)}")
    source = STARTER_DIR / pack
    done = []
    config_path.parent.mkdir(parents=True, exist_ok=True)
    if config_path.exists() and not force:
        done.append(f"kept your {config_path.name}")
    else:
        text = starter_text(pack, timezone=timezone, invites=invites, port=port,
                            host="0.0.0.0" if docker else None)
        with config_path.open("w", encoding="utf-8", newline="\n") as fh:
            fh.write(text)
        done.append(f"wrote {config_path} (the {pack} starter)")
    workflows = config_path.parent / "workflows"
    workflows.mkdir(exist_ok=True)
    added = []
    for wf in sorted((source / "workflows").glob("*.yaml")):
        target = workflows / wf.name
        if not target.exists():
            shutil.copyfile(wf, target)
            added.append(wf.name)
    if added:
        done.append(f"added {len(added)} workflow file(s) to {workflows}")
    return done


def slack_members(client_factory: Callable, bot_token: str, limit: int = 2000) -> list[dict]:
    """People in the workspace, for pickers: [{id, name, handle}], sorted by name.
    Leaves out bots, Slackbot, deactivated accounts and guests' duplicates."""
    members, cursor = [], None
    client = client_factory(bot_token)
    while len(members) < limit:
        try:
            page = client.users_list(limit=200, cursor=cursor) if cursor else client.users_list(limit=200)
        except Exception:
            break
        for m in page.get("members") or []:
            if m.get("deleted") or m.get("is_bot") or m.get("id") == "USLACKBOT" or m.get("is_app_user"):
                continue
            profile = m.get("profile") or {}
            name = profile.get("real_name") or m.get("real_name") or m.get("name") or m["id"]
            handle = str(m.get("name") or "")
            members.append({"id": m["id"], "name": str(name),
                            "handle": handle if handle.lower() != str(name).lower() else ""})
        cursor = (page.get("response_metadata") or {}).get("next_cursor")
        if not cursor:
            break
    return sorted(members, key=lambda x: x["name"].lower())[:limit]


def write_secrets(config_path: Path, *, bot_token: str, app_token: str, postgres: bool = False) -> str | None:
    """Save the tokens (and, for the Postgres container, a database password) in
    .env next to the settings. Returns the DATABASE_URL it wrote, if any."""
    values = {"SLACK_BOT_TOKEN": bot_token, "SLACK_APP_TOKEN": app_token}
    database_url = None
    if postgres:
        # The Postgres container reads only its own file, so it never sees the Slack tokens.
        db_password = secrets.token_hex(24)
        database_url = f"postgresql+psycopg://firstresponder:{db_password}@db/firstresponder"
        values["DATABASE_URL"] = database_url
        update_env(config_path.parent / "postgres.env", {"POSTGRES_PASSWORD": db_password})
    update_env(config_path.parent / ".env", values)
    return database_url


def create_admin(repo, *, username: str, password: str, email: str = "", slack_user_id: str | None = None, now):
    """The first web UI account. Raises web.auth.AuthError for a bad name or password."""
    from .web import auth

    user = auth.create_user(repo, username, password, "admin", now=now)
    if email or slack_user_id:
        repo.update_user(user.id, email=email or None, slack_user_id=slack_user_id)
    return user


def send_welcome(client_factory: Callable, bot_token: str, slack_user_id: str, **text_args) -> str | None:
    """DM the welcome guide. Returns an error to show, or None."""
    try:
        client_factory(bot_token).chat_postMessage(channel=slack_user_id, text=welcome_text(**text_args))
        return None
    except Exception as exc:
        return _slack_error(exc)


def free_port(host: str, start: int, tries: int = 20) -> int:
    """start, or the next port that nothing is listening on."""
    import socket

    probe = "127.0.0.1" if host in ("0.0.0.0", "") else host
    for port in range(start, start + tries):
        # Something answering here? (On Windows a bind can succeed even then.)
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            sock.settimeout(0.3)
            if sock.connect_ex((probe, port)) == 0:
                continue
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
            try:
                sock.bind((host if host != "0.0.0.0" else "", port))
                return port
            except OSError:
                continue
    return start


# ---- the Getting started checklist ----------------------------------------------------------------------

PAGING_ACTIONS = ("pagerduty.event", "opsgenie.alert")


def getting_started(config, repo, workflows) -> list[dict]:
    """The dashboard's checklist, in the order we suggest. Each item: key, title,
    why (one sentence), done. What each item links to is decided by the web UI."""
    incidents = repo.list_incidents(limit=500)
    users = [u for u in repo.users() if not u.disabled]
    return [
        {"key": "slack", "title": "Connect Slack", "done": True,
         "why": "FirstResponder is connected and listening for /ir."},
        {"key": "practice", "title": "Run a practice incident", "done": any(i.is_drill for i in incidents),
         "why": "See the whole flow safely: a marked channel with only you in it, no paging, left out of the metrics."},
        {"key": "announce", "title": "Create an #incidents channel", "done": bool(config.announce_channel),
         "why": "A public channel that gets a short notice whenever an incident is declared, so people know where "
                "to look."},
        {"key": "types", "title": "Review incident types and severities",
         "done": bool(repo.get_state("onboarding.types_reviewed")),
         "why": "Start from the defaults, or switch to the security team template while nothing is customised."},
        {"key": "invites", "title": "Choose who responds to each kind of incident",
         "done": any(t.invite_users or t.invite_groups for t in config.incident_types),
         "why": "People added to an incident's channel as soon as it is declared. The declarer is always added."},
        {"key": "paging", "title": "Connect paging",
         "done": any(w.enabled and any(st.action in PAGING_ACTIONS for st in w.steps) for w in workflows),
         "why": "Page on-call through PagerDuty or Opsgenie for serious incidents."},
        {"key": "teammates", "title": "Invite your teammates", "done": len(users) > 1 or bool(config.web.sso),
         "why": "Give colleagues their own logins, or turn on Sign in with Slack."},
    ]


def practice_declaration(config, now):
    """The practice incident started from the Getting started checklist."""
    from datetime import timedelta

    from .forms import Declaration

    types = [t.slug for t in config.incident_types]
    severities = [s.slug for s in config.severities]
    return Declaration(
        name="Practice: getting to know FirstResponder",
        summary="A practice run. Nothing is wrong: try the buttons on the pinned card.",
        type_slug=config.default_incident_type or types[0],
        severity_slug=severities[len(severities) // 2],
        current_status="- Practising",
        next_steps="- Post an update\n- Assign a role\n- Add a task\n- Resolve it",
        next_update=now + timedelta(minutes=30),
        drill=True,
    )


# ---- secrets the settings refer to -------------------------------------------------------------------

def required_secrets(config, workflows) -> dict[str, str]:
    """Environment variables the settings and enabled workflows refer to: name -> where."""
    out: dict[str, str] = {}
    for hook in config.webhooks:
        out.setdefault(hook.secret_env, f"webhook {hook.name}")
    if config.web.enabled and config.web.sso:
        out.setdefault(config.web.sso.client_secret_env, "web.sso")
    if config.zoom.enabled:
        for name in ("ZOOM_ACCOUNT_ID", "ZOOM_CLIENT_ID", "ZOOM_CLIENT_SECRET"):
            out.setdefault(name, "zoom")
    for wf in workflows:
        if not wf.enabled:
            continue
        for step in wf.steps:
            for key in ("routing_key_env", "email_env", "token_env", "api_key_env"):
                if step.params.get(key):
                    out.setdefault(str(step.params[key]), f"workflow {wf.id}")
            for name in (step.params.get("headers_from_env") or {}).values():
                out.setdefault(str(name), f"workflow {wf.id}")
    return out


# ---- welcome ---------------------------------------------------------------------------------------

def welcome_text(*, command: str, team: str, web_url: str, username: str | None, config_path: Path,
                 pack: str) -> str:
    lines = [f":wave: *FirstResponder is set up{f' in {team}' if team else ''}.* Here is how to start:",
             f"• *Try it safely:* `{command} drill` starts a practice incident. Nothing is paged, only you are "
             "invited, and it stays out of the metrics. Try every button on the pinned card.",
             f"• *A real incident:* `{command}` (or `{command} security`). Everything else: `{command} help`."]
    if web_url:
        lines.append(f"• *Web UI:* {web_url}" + (f" (user `{username}`, password shown in the setup window)"
                                                 if username else ""))
    lines += [f"• *Make it yours:* who is invited to each kind of incident, runbooks and workflows are in "
              f"`{config_path}`, or under Settings in the web UI. You started from the *{pack}* starter.",
              "• *Paging:* the `page-on-call` workflow pages through PagerDuty once you add its key "
              "(instructions are in the file). Practice incidents never page.",
              "• *Check the setup any time:* `python -m firstresponder doctor`."]
    return "\n".join(lines)


# ---- setup -------------------------------------------------------------------------------------------

@dataclass
class SetupOptions:
    config_path: Path
    pack: str | None = None
    bot_token: str | None = None
    app_token: str | None = None
    email: str | None = None
    timezone: str | None = None
    postgres: bool = False
    force: bool = False
    interactive: bool = True
    skip_slack_check: bool = False


def run_setup(opts: SetupOptions, *, ask: Callable[[str], str], ask_secret: Callable[[str], str],
              out: Callable[[str], None], client_factory: Callable, env=os.environ, repo_factory=None,
              now=None) -> int:
    """The guided first run. Returns an exit code."""
    from datetime import datetime, timezone as tz
    from zoneinfo import ZoneInfo

    now = now or datetime.now(tz.utc)
    docker = in_docker(env)

    def question(prompt: str, default: str = "") -> str:
        if not opts.interactive:
            return default
        answer = ask(f"{prompt}{f' [{default}]' if default else ''}: ").strip()
        return answer or default

    out("FirstResponder setup\n====================\n")

    # 1. Starter pack
    pack = opts.pack
    while pack not in PACKS:
        pack = question("Starter: 'general' (outages, security, data) or 'security' (adds phishing, compromised "
                        "accounts, ransomware, data breach, a Legal role and a materiality form)", "general").lower()
        if pack not in PACKS and not opts.interactive:
            out(f"Unknown starter {pack!r}; choose general or security.")
            return 2

    # 2. Slack app and tokens
    bot, app = opts.bot_token or env.get("SLACK_BOT_TOKEN"), opts.app_token or env.get("SLACK_APP_TOKEN")
    if not (bot and app):
        out("1. Create the Slack app. Open this link (it fills in everything), pick your workspace, and create it:\n")
        out(f"   {manifest_link()}\n")
        out("2. Basic Information → App-Level Tokens → Generate, with the scope connections:write (xapp-...).")
        out("3. Install App → Install to Workspace, then copy the Bot User OAuth Token (xoxb-...).\n")
        if not opts.interactive:
            out("Pass --bot-token and --app-token (or set SLACK_BOT_TOKEN and SLACK_APP_TOKEN).")
            return 2
    check = SlackCheck(ok=True)
    for attempt in range(3):
        if not bot or attempt:
            bot = ask_secret("Bot token (xoxb-..., not shown): ").strip()
        if not app or attempt:
            app = ask_secret("App-level token (xapp-..., not shown): ").strip()
        if opts.skip_slack_check:
            break
        check = check_slack(bot, app, client_factory)
        if check.ok:
            break
        for problem in check.problems:
            out(f"  ✗ {problem}")
        if not opts.interactive:
            return 1
    if not check.ok:
        out("Setup stopped: the Slack tokens did not work.")
        return 1
    if not opts.skip_slack_check:
        out(f"  ✓ Connected to Slack{f' workspace {check.team}' if check.team else ''}.")
        for scope, why in check.optional_missing.items():
            out(f"  · Optional scope {scope} is not granted: needed for {why}.")

    # 3. A few answers
    email = opts.email if opts.email is not None else question(
        "Your Slack email, for a welcome message and your web UI account (Enter to skip)")
    email = email.strip().lower() if email and _EMAIL.match(email.strip()) else ""
    zone = opts.timezone if opts.timezone is not None else question("Time zone for channel names (IANA name)", "UTC")
    try:
        ZoneInfo(zone or "UTC")
    except Exception:
        out(f"  · Unknown time zone {zone!r}; using UTC.")
        zone = "UTC"
    # 4. Files
    for line in install_starter(pack, opts.config_path, timezone=zone or "UTC", docker=docker, force=opts.force):
        out(f"  ✓ {line[0].upper() + line[1:]}")
    out("  · Who is invited to each kind of incident: set it per incident type under Settings in the web UI, "
        "or invite_users in the settings file.")
    database_url = write_secrets(opts.config_path, bot_token=bot, app_token=app, postgres=opts.postgres) \
        or env.get("DATABASE_URL") or default_database_url(env)
    env_path = opts.config_path.parent / ".env"
    out(f"  ✓ Saved the tokens{' and the database address' if opts.postgres else ''} in {env_path} "
        "(keep it out of version control)")

    # 5. Database and the first web UI account
    from .config import load_config

    config = load_config(str(opts.config_path))
    username, password = None, None
    try:
        if opts.postgres:
            raise _Deferred()
        repo = (repo_factory or _repository)(database_url)
        if repo.users():
            out("  ✓ Database ready; web UI accounts already exist, none added.")
        else:
            username = _username(email)
            password = secrets.token_urlsafe(15)
            slack_id = _lookup(client_factory, bot, email) if email and not opts.skip_slack_check else None
            create_admin(repo, username=username, password=password, email=email, slack_user_id=slack_id, now=now)
            out(f"  ✓ Database ready; created web UI admin '{username}'.")
    except _Deferred:
        out("  · Postgres starts with FirstResponder; create the web UI admin after the first start (below).")
    except Exception as exc:
        out(f"  ✗ Could not prepare the database ({exc}). Start the database, then run "
            "`python -m firstresponder user create admin --role admin --generate`.")

    # 6. Welcome message
    port = config.api.port
    web_url = config.web.public_url or (f"http://127.0.0.1:{port}" if config.web.enabled else "")
    if email and not opts.skip_slack_check:
        slack_id = _lookup(client_factory, bot, email)
        if slack_id:
            problem = send_welcome(client_factory, bot, slack_id, command=config.slash_command, team=check.team,
                                   web_url=web_url, username=username, config_path=opts.config_path, pack=pack)
            out("  ✓ Sent you a welcome message in Slack." if problem is None
                else f"  · Could not send the welcome message ({problem}).")
        else:
            out(f"  · No Slack user with the email {email}; no welcome message.")

    # 7. What next
    out("\nDone.")
    if password:
        out(f"\n  Web UI account: {username}\n  Password (shown once, change it under Account): {password}\n")
    compose = "docker compose -f docker-compose.yml -f docker-compose.postgres.yml" if opts.postgres else "docker compose"
    out(f"Start FirstResponder:  {compose + ' up -d' if docker or opts.postgres else 'python -m firstresponder'}")
    if opts.postgres:
        out(f"Create your web login: {compose} exec firstresponder python -m firstresponder user create admin "
            "--role admin --generate")
    if web_url:
        out(f"Web UI:                {web_url}")
    out(f"Then in Slack:         {config.slash_command} drill   (a practice incident)")
    out("Check the setup:       python -m firstresponder doctor")
    return 0


class _Deferred(Exception):
    """The database is not reachable from setup yet (Postgres starts with the app)."""


def _repository(url: str):
    from .db import Repository

    return Repository(url)


def _username(email: str) -> str:
    base = re.sub(r"[^a-z0-9._-]", "-", (email.split("@")[0] if email else "admin").lower()).strip("-.") or "admin"
    return base[:32]


def _lookup(client_factory, bot_token: str, email: str) -> str | None:
    try:
        return client_factory(bot_token).users_lookupByEmail(email=email)["user"]["id"]
    except Exception:
        return None


# ---- doctor ------------------------------------------------------------------------------------------

def run_doctor(config_path: Path, *, env=os.environ, client_factory: Callable, out: Callable[[str], None]) -> int:
    """Check everything FirstResponder needs. Returns 1 if something is broken."""
    from .config import ConfigError, load_config

    failed = False

    def ok(msg):
        out(f"  OK    {msg}")

    def warn(msg):
        out(f"  WARN  {msg}")

    def fail(msg):
        nonlocal failed
        failed = True
        out(f"  FAIL  {msg}")

    out("FirstResponder doctor\n")
    config = workflows = None
    if not config_path.is_file():
        fail(f"No settings file at {config_path}. Run: python -m firstresponder setup")
    else:
        try:
            config = load_config(str(config_path))
            ok(f"Settings {config_path} ({len(config.incident_types)} incident types)")
        except ConfigError as exc:
            fail(f"Settings {config_path}: {exc}")
    if config is not None:
        from .workflows import WorkflowError, load_workflows
        from .wftest import strict_problems

        directory = config_path.resolve().parent / config.workflows_dir
        try:
            workflows = load_workflows(directory, config)
            problems = strict_problems(workflows, config)
            if problems:
                fail("Workflow templates refer to things that do not exist: " + "; ".join(problems[:3]))
            else:
                enabled = sum(1 for w in workflows if w.enabled)
                ok(f"Workflows ({enabled} enabled, {len(workflows) - enabled} switched off)")
        except WorkflowError as exc:
            fail(f"Workflows: {exc}")
        if workflows is not None:
            missing = {n: w for n, w in required_secrets(config, workflows).items() if not env.get(n)}
            for name, where in sorted(missing.items()):
                fail(f"{name} is not set (needed by {where}); add it to .env next to the settings")
            if not missing:
                ok("Every secret the settings and enabled workflows need is set")

    bot, app = env.get("SLACK_BOT_TOKEN"), env.get("SLACK_APP_TOKEN")
    if not (bot and app):
        fail("SLACK_BOT_TOKEN and SLACK_APP_TOKEN are not set. Run: python -m firstresponder setup")
    else:
        check = check_slack(bot, app, client_factory)
        if check.ok:
            ok(f"Slack: connected{f' to {check.team}' if check.team else ''}; both tokens work")
            for scope, why in check.optional_missing.items():
                warn(f"Slack scope {scope} is not granted: needed for {why}")
        for problem in check.problems:
            fail(f"Slack: {problem}")

    url = env.get("DATABASE_URL") or default_database_url(env)
    users = None
    try:
        from alembic.runtime.migration import MigrationContext
        from alembic.script import ScriptDirectory
        from sqlalchemy import create_engine

        from .migrate import alembic_config

        engine = create_engine(url)
        with engine.connect() as conn:
            current = MigrationContext.configure(conn).get_current_revision()
            head = ScriptDirectory.from_config(alembic_config(conn)).get_current_head()
            if current is None:
                warn("Database is empty; FirstResponder creates its tables when it starts")
            elif current != head:
                warn(f"Database schema is at {current}; FirstResponder upgrades it to {head} when it starts")
            else:
                ok(f"Database ({engine.dialect.name}) is up to date")
                from sqlalchemy import text

                users = conn.execute(text("SELECT count(*) FROM users WHERE disabled = :f"), {"f": False}).scalar()
        engine.dispose()
    except Exception as exc:
        fail(f"Database {url.split('@')[-1]}: {exc.__class__.__name__}: {str(exc)[:200]}")

    if config is not None and config.web.enabled:
        if users == 0:
            fail("The web UI is on but has no accounts. Run: python -m firstresponder user create admin "
                 "--role admin --generate")
        elif users:
            ok(f"Web UI: {users} active account(s)")
        if config.web.sso and not (config.web.public_url or "").startswith("https://"):
            fail("Single sign-on needs web.public_url to be an https:// address")
        if not config.web.public_url:
            warn("web.public_url is not set, so Slack messages have no links to the web UI")
        if config.api.host == "0.0.0.0" and not in_docker(env):
            warn("api.host is 0.0.0.0: the web UI is reachable from other machines without TLS; "
                 "use 127.0.0.1 behind a reverse proxy")

    out("\n" + ("Something needs fixing (see FAIL above)." if failed else "Everything FirstResponder needs is in place."))
    return 1 if failed else 0
