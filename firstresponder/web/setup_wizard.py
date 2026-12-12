"""The first-run setup wizard, in the browser.

When FirstResponder starts without Slack tokens, serve_setup() runs this small
web app instead of the bot, prints its address and a one-time setup code, and
returns once the wizard has written everything; FirstResponder then starts as
usual, on the same address.

Steps: Slack (create the app from the manifest, paste and check the tokens)
→ starter (general or security) → people (who is invited to each kind of
incident, picked from the Slack workspace; a time zone) → your account (the
first admin, and you in Slack for the welcome message) → review → done.

Only someone with the setup code can use it: the code is printed where
FirstResponder runs, and a wrong code ten times locks the wizard until a
restart. The address is local (127.0.0.1) unless FirstResponder runs in Docker.
"""

from __future__ import annotations

import hmac
import logging
import os
import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable
from zoneinfo import ZoneInfo, available_timezones

from fastapi import FastAPI, Request
from fastapi.responses import HTMLResponse, RedirectResponse
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from .. import __version__, onboarding

log = logging.getLogger(__name__)
HERE = Path(__file__).resolve().parent
STEPS = (("slack", "Connect Slack"), ("starter", "Choose a starter"), ("people", "Who responds"),
         ("account", "Your account"), ("review", "Review"))
MAX_CODE_TRIES = 10
_ZONES = sorted(z for z in available_timezones() if "/" in z and not z.startswith(("Etc/", "SystemV/", "posix/",
                                                                                     "right/")))


@dataclass
class WizardState:
    code: str
    session: str = ""
    csrf: str = ""
    tries: int = 0
    bot_token: str = ""
    app_token: str = ""
    team: str = ""
    optional_missing: dict = field(default_factory=dict)
    members: list = field(default_factory=list)
    pack: str = "general"
    invites: dict = field(default_factory=dict)       # type slug -> [Slack IDs or emails]
    timezone: str = "UTC"
    username: str = ""
    password: str = ""
    email: str = ""
    me: str = ""                                       # the admin's Slack user ID
    done: bool = False
    finished_lines: list = field(default_factory=list)

    def reached(self, step: str) -> bool:
        need = {"slack": True, "starter": bool(self.bot_token), "people": bool(self.bot_token),
                "account": bool(self.bot_token), "review": bool(self.bot_token and self.username)}
        return need[step]


def create_setup_app(config_path: Path, *, code: str, client_factory: Callable, repo_factory: Callable,
                     on_done: Callable[[], None], port: int, docker: bool = False, env=os.environ,
                     clock: Callable[[], datetime] | None = None) -> FastAPI:
    clock = clock or (lambda: datetime.now(timezone.utc))
    state = WizardState(code=code)
    existing_config = config_path.exists()
    app = FastAPI(docs_url=None, redoc_url=None, openapi_url=None)
    templates = Jinja2Templates(directory=str(HERE / "templates"))
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    @app.middleware("http")
    async def headers(request: Request, call_next):
        response = await call_next(request)
        response.headers.setdefault("Content-Security-Policy",
                                    "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
                                    "frame-ancestors 'none'; form-action 'self'; base-uri 'none'")
        response.headers.setdefault("Cache-Control", "no-store")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("Referrer-Policy", "no-referrer")
        return response

    def page(request: Request, step: str, **ctx) -> HTMLResponse:
        return templates.TemplateResponse(request, "setup.html", {
            "step": step, "steps": STEPS, "s": state, "version": __version__, "csrf": state.csrf,
            "existing_config": existing_config, **ctx})

    def unlocked(request: Request) -> bool:
        cookie = request.cookies.get("fr_setup", "")
        return bool(state.session) and hmac.compare_digest(cookie, state.session)

    async def form_of(request: Request):
        """The submitted form, if the session and CSRF token are right; else None."""
        if not unlocked(request):
            return None
        form = await request.form()
        if not hmac.compare_digest(str(form.get("csrf", "")), state.csrf):
            return None
        return form

    def go(step: str) -> RedirectResponse:
        return RedirectResponse(f"/setup/{step}", status_code=303)

    # ---- unlock with the setup code ----------------------------------------------------------------

    @app.get("/", include_in_schema=False)
    @app.get("/login", include_in_schema=False)
    def root():
        return RedirectResponse("/setup", status_code=303)

    @app.get("/setup", response_class=HTMLResponse)
    def start(request: Request):
        if state.done:
            return page(request, "done")
        if unlocked(request):
            return go("slack")
        return page(request, "code", locked=state.tries >= MAX_CODE_TRIES)

    @app.post("/setup/code")
    async def check_code(request: Request):
        form = await request.form()
        if state.tries >= MAX_CODE_TRIES:
            return page(request, "code", locked=True)
        given = str(form.get("code", "")).strip().upper().replace(" ", "")
        if not hmac.compare_digest(given, state.code.replace("-", "")) and \
                not hmac.compare_digest(given, state.code):
            state.tries += 1
            time.sleep(0.5)
            return page(request, "code", error="That is not the setup code. It is printed where FirstResponder "
                                               "is running.", locked=state.tries >= MAX_CODE_TRIES)
        state.session, state.csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        response = go("slack")
        response.set_cookie("fr_setup", state.session, httponly=True, samesite="strict", path="/setup")
        return response

    # ---- 1. Slack ---------------------------------------------------------------------------------------

    @app.get("/setup/slack", response_class=HTMLResponse)
    def slack_page(request: Request):
        if not unlocked(request):
            return RedirectResponse("/setup", status_code=303)
        return page(request, "slack", manifest_link=onboarding.manifest_link())

    @app.post("/setup/slack")
    async def slack_submit(request: Request):
        form = await form_of(request)
        if form is None:
            return RedirectResponse("/setup", status_code=303)
        bot = str(form.get("bot_token", "")).strip() or state.bot_token
        app_token = str(form.get("app_token", "")).strip() or state.app_token
        check = onboarding.check_slack(bot, app_token, client_factory)
        if not check.ok:
            return page(request, "slack", manifest_link=onboarding.manifest_link(), errors=check.problems)
        state.bot_token, state.app_token, state.team = bot, app_token, check.team
        state.optional_missing = check.optional_missing
        state.members = onboarding.slack_members(client_factory, bot)
        return go("account" if existing_config else "starter")

    # ---- 2. starter -------------------------------------------------------------------------------------

    @app.get("/setup/starter", response_class=HTMLResponse)
    def starter_page(request: Request):
        if not (unlocked(request) and state.reached("starter")):
            return RedirectResponse("/setup", status_code=303)
        packs = {p: onboarding.starter_types(p) for p in onboarding.PACKS}
        return page(request, "starter", packs=packs)

    @app.post("/setup/starter")
    async def starter_submit(request: Request):
        form = await form_of(request)
        if form is None or not state.reached("starter"):
            return RedirectResponse("/setup", status_code=303)
        pack = str(form.get("pack", ""))
        if pack in onboarding.PACKS:
            if pack != state.pack:
                state.invites = {}
            state.pack = pack
        return go("people")

    # ---- 3. people --------------------------------------------------------------------------------------

    @app.get("/setup/people", response_class=HTMLResponse)
    def people_page(request: Request):
        if not (unlocked(request) and state.reached("people")):
            return RedirectResponse("/setup", status_code=303)
        return page(request, "people", types=onboarding.starter_types(state.pack), zones=_ZONES, emails=_emails(state))

    @app.post("/setup/people")
    async def people_submit(request: Request):
        form = await form_of(request)
        if form is None or not state.reached("people"):
            return RedirectResponse("/setup", status_code=303)
        known = {m["id"] for m in state.members}
        invites, bad = {}, []
        for slug, _name in onboarding.starter_types(state.pack):
            chosen = [str(v) for v in form.getlist(f"invite_{slug}") if str(v) in known]
            for email in str(form.get(f"emails_{slug}", "")).replace(";", ",").split(","):
                email = email.strip().lower()
                if not email:
                    continue
                if onboarding._EMAIL.match(email):
                    chosen.append(email)
                else:
                    bad.append(email)
            invites[slug] = list(dict.fromkeys(chosen))
        state.invites = invites
        zone = str(form.get("timezone", "") or "UTC")
        try:
            ZoneInfo(zone)
            state.timezone = zone
        except Exception:
            bad.append(zone)
        if bad:
            return page(request, "people", types=onboarding.starter_types(state.pack), zones=_ZONES,
                        emails=_emails(state), errors=[f"Not an email address or time zone: {', '.join(bad)}"])
        return go("account")

    # ---- 4. account -------------------------------------------------------------------------------------

    @app.get("/setup/account", response_class=HTMLResponse)
    def account_page(request: Request):
        if not (unlocked(request) and state.reached("account")):
            return RedirectResponse("/setup", status_code=303)
        return page(request, "account")

    @app.post("/setup/account")
    async def account_submit(request: Request):
        from . import auth

        form = await form_of(request)
        if form is None or not state.reached("account"):
            return RedirectResponse("/setup", status_code=303)
        username = str(form.get("username", "")).strip().lower()
        password, again = str(form.get("password", "")), str(form.get("password2", ""))
        me = str(form.get("me", ""))
        errors = []
        if not auth._USERNAME.match(username):
            errors.append("User names are 1-32 lowercase letters, numbers, dots, dashes or underscores.")
        if password != again:
            errors.append("The two passwords are not the same.")
        else:
            try:
                auth.check_new_password(password, username)
            except auth.AuthError as exc:
                errors.append(str(exc))
        if me and me not in {m["id"] for m in state.members}:
            errors.append("Pick yourself from the list, or leave it empty.")
        if errors:
            return page(request, "account", errors=errors, username=username, me=me)
        state.username, state.password, state.me = username, password, me
        state.email = str(form.get("email", "")).strip().lower()
        return go("review")

    # ---- 5. review and finish -------------------------------------------------------------------------

    @app.get("/setup/review", response_class=HTMLResponse)
    def review_page(request: Request):
        if not (unlocked(request) and state.reached("review")):
            return RedirectResponse("/setup", status_code=303)
        names = {m["id"]: m["name"] for m in state.members}
        types = [] if existing_config else onboarding.starter_types(state.pack)
        return page(request, "review", types=types, names=names, port=port)

    @app.post("/setup/review")
    async def finish(request: Request):
        form = await form_of(request)
        if form is None or not state.reached("review") or state.done:
            return RedirectResponse("/setup", status_code=303)
        lines = onboarding.install_starter(state.pack, config_path, timezone=state.timezone,
                                           invites=state.invites, port=port, docker=docker)
        onboarding.write_secrets(config_path, bot_token=state.bot_token, app_token=state.app_token)
        lines.append("saved the Slack tokens in .env next to the settings")
        url = env.get("DATABASE_URL") or onboarding.default_database_url(env)
        repo = repo_factory(url)
        if repo.users():
            lines.append("web UI accounts already exist; yours was not added")
        else:
            onboarding.create_admin(repo, username=state.username, password=state.password, email=state.email,
                                    slack_user_id=state.me or None, now=clock())
            lines.append(f"created your web UI account '{state.username}'")
        state.password = ""
        if state.me:
            from ..config import load_config

            config = load_config(str(config_path))
            problem = onboarding.send_welcome(
                client_factory, state.bot_token, state.me, command=config.slash_command, team=state.team,
                web_url=config.web.public_url or f"http://127.0.0.1:{port}", username=state.username,
                config_path=config_path, pack=state.pack)
            lines.append("sent you a welcome message in Slack" if problem is None
                         else f"could not send the welcome message ({problem})")
        state.finished_lines, state.done = lines, True
        state.bot_token = state.app_token = ""
        on_done()
        return page(request, "done")

    @app.get("/healthz", include_in_schema=False)
    def health():
        return {"ok": True, "setup": True}

    return app


def _emails(state: WizardState) -> dict:
    return {slug: ", ".join(p for p in people if "@" in p) for slug, people in state.invites.items()}


def setup_code() -> str:
    alphabet = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"            # no 0/O or 1/I
    raw = "".join(secrets.choice(alphabet) for _ in range(8))
    return f"{raw[:4]}-{raw[4:]}"


def serve_setup(config_path: Path, *, docker: bool = False) -> None:
    """Serve the wizard until it is finished. Uses the settings' address if there
    are settings, otherwise 127.0.0.1:8080 (0.0.0.0 in Docker), moving to the next
    free port if 8080 is taken (and saving that port in the settings)."""
    import uvicorn
    from slack_sdk import WebClient

    from ..db import Repository

    host, port = ("0.0.0.0" if docker else "127.0.0.1"), 8080
    if config_path.exists():
        try:
            from ..config import load_config

            api = load_config(str(config_path)).api
            host, port = api.host, api.port
        except Exception:
            pass
    if not docker:
        port = onboarding.free_port(host, port)
    code = setup_code()
    server_box: dict = {}
    app = create_setup_app(config_path, code=code, client_factory=lambda token: WebClient(token=token),
                           repo_factory=Repository, on_done=lambda: server_box["server"].__setattr__(
                               "should_exit", True), port=port, docker=docker)
    shown = "localhost" if host in ("0.0.0.0", "127.0.0.1") else host
    banner = (f"\n  FirstResponder is not set up yet. Open this page to set it up:\n\n"
              f"      http://{shown}:{port}/setup\n\n"
              f"  Setup code: {code}\n\n"
              f"  (Prefer the terminal? Stop this and run: python -m firstresponder setup)\n")
    print(banner, flush=True)
    server = uvicorn.Server(uvicorn.Config(app, host=host, port=port, log_level="warning"))
    server_box["server"] = server
    server.run()
    if not config_path.exists() or not (config_path.parent / ".env").exists():
        raise SystemExit("Setup was not finished.")
    print("\n  Setup is done. Starting FirstResponder...\n", flush=True)
