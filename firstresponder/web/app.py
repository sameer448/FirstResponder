"""Web UI routes. Server-rendered pages, no external scripts or fonts (it
works offline and behind a strict Content-Security-Policy). Every page
needs a signed-in user; every form carries the session's CSRF token.

Roles: viewer (read), responder (+ notes and tasks), admin (+ settings)."""

from __future__ import annotations

import hmac
import json
import mimetypes
import re
import secrets
import threading
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable
from urllib.parse import quote, urlsplit
from zoneinfo import available_timezones

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, PlainTextResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from jinja2 import Environment, FileSystemLoader, select_autoescape
from starlette.concurrency import run_in_threadpool

from .. import __version__, retro
from ..apikeys import ApiKeyError, create_key
from ..config import RESOLVED, ConfigError
from ..events import EVENT_TYPES, incident_dict
from ..fields import CHOICE_TYPES, CONTROLLER_TYPES, FIELD_TYPES, FORMS
from ..service import IncidentError
from ..settings_store import flow, flow_list
from ..workflows import ACTIONS, TRIGGERS, WorkflowEngine, WorkflowError, parse_workflow
from . import auth

HERE = Path(__file__).resolve().parent
mimetypes.add_type("font/woff2", ".woff2")  # not registered on every OS
COOKIE = "fr_session"
_SLACK_USER = re.compile(r"^[UW][A-Z0-9]{2,}$")

NEW_WORKFLOW = """\
id: my-workflow
name: Describe what this workflow does
description: Optional longer explanation.
enabled: true
triggers: [incident.declared]
when:
  match: all
  rules:
    - {field: incident.severity, is: sev1}
steps:
  - action: slack.post_message
    text: "{{ incident.identifier }} is a SEV1. Lead: {{ incident.lead | mention }}"
"""


class _Redirect(Exception):
    def __init__(self, url: str):
        self.url = url


@dataclass
class View:
    user: object
    session: object

    @property
    def actor(self) -> str:
        """Signed in with Slack: the Slack user (shown as a mention). Otherwise web:<name>."""
        return getattr(self.user, "slack_user_id", None) or f"web:{self.user.username}"

    @property
    def who(self) -> str:
        return f"web:{self.user.username}"

    def can(self, role: str) -> bool:
        return auth.role_at_least(self.user.role, role)


class People:
    """Slack user ID -> display name, cached for an hour."""

    def __init__(self, service, ttl: float = 3600.0):
        self.service, self.ttl = service, ttl
        self._cache: dict[str, tuple[float, str]] = {}
        self._lock = threading.Lock()

    def name(self, user_id: str | None) -> str:
        if not user_id:
            return ""
        if not _SLACK_USER.match(user_id):
            return user_id
        with self._lock:
            hit = self._cache.get(user_id)
        if hit and hit[0] > time.monotonic():
            return hit[1]
        name = user_id
        try:
            profile = self.service.slack.users_info(user=user_id)["user"]
            name = (profile.get("profile", {}).get("display_name") or profile.get("real_name")
                    or profile.get("name") or user_id)
        except Exception:
            pass
        with self._lock:
            self._cache[user_id] = (time.monotonic() + self.ttl, name)
        return name


def mount_web(app: FastAPI, *, runtime, store, clock: Callable[[], datetime] | None = None,
              throttle: auth.LoginThrottle | None = None, audit=None, sso_session=None) -> None:
    """sso_session: the HTTP session used to talk to the identity provider (tests pass a fake)."""
    from ..audit import NullAudit

    service = runtime.service
    repo = service.repo
    clock = clock or (lambda: datetime.now(timezone.utc))
    audit = audit or NullAudit()
    sso_clients: dict = {}
    throttle = throttle or auth.LoginThrottle()
    people = People(service)
    flashes: dict[int, list[tuple[str, str]]] = {}
    shown_secrets: dict[int, tuple[str, str]] = {}  # session id -> (label, secret) shown once

    @app.middleware("http")
    async def security_headers(request: Request, call_next):
        response = await call_next(request)
        if not request.url.path.startswith(("/api/", "/docs", "/openapi.json", "/redoc")):
            response.headers.setdefault(
                "Content-Security-Policy",
                "default-src 'self'; img-src 'self' data:; style-src 'self'; script-src 'self'; "
                "frame-ancestors 'none'; form-action 'self'; base-uri 'none'")
            response.headers.setdefault("Cache-Control", "no-store")
        response.headers.setdefault("X-Frame-Options", "DENY")
        response.headers.setdefault("X-Content-Type-Options", "nosniff")
        response.headers.setdefault("Referrer-Policy", "same-origin")
        return response

    env = Environment(loader=FileSystemLoader(HERE / "templates"), autoescape=select_autoescape(["html"]),
                      trim_blocks=True, lstrip_blocks=True)
    app.mount("/static", StaticFiles(directory=HERE / "static"), name="static")

    # ---- formatting helpers for templates --------------------------------------------

    def cfg():
        return service.config

    def local(dt: datetime | str | None, fmt: str = "%b %d, %H:%M") -> str:
        if dt is None:
            return "–"
        if isinstance(dt, str):  # ISO timestamps kept in JSON (e.g. a workflow step's next try)
            try:
                dt = datetime.fromisoformat(dt)
            except ValueError:
                return dt
        return dt.astimezone(cfg().tz).strftime(fmt)

    def ago(dt: datetime | None) -> str:
        if dt is None:
            return ""
        delta = clock() - dt
        future = delta.total_seconds() < 0
        secs = abs(int(delta.total_seconds()))
        if secs < 60:
            text = "just now" if not future else "in under a minute"
            return text
        for unit, size in (("d", 86400), ("h", 3600), ("m", 60)):
            if secs >= size:
                value = f"{secs // size}{unit}"
                return f"in {value}" if future else f"{value} ago"
        return ""

    def dur(a: datetime | None, b: datetime | None) -> str:
        from ..messages import duration

        return duration((b or clock()) - a) if a else ""

    def sev_rank(slug: str | None) -> int:
        for i, s in enumerate(cfg().severities):
            if s.slug == slug:
                return min(i + 1, 5)
        return 5

    def name_of(lookup, slug):
        found = lookup(slug)
        return found.name if found else (slug or "")

    def initials(name: str | None) -> str:
        words = [w for w in re.split(r"[\s._@-]+", str(name or "")) if w and w[0].isalnum()]
        if not words:
            return "?"
        return (words[0][0] + (words[1][0] if len(words) > 1 else words[0][1:2])).upper()

    def tone(key: str | None) -> int:
        import zlib

        return zlib.crc32(str(key or "").encode()) % 8

    def status_tone(slug: str | None) -> str:
        if slug == RESOLVED.slug:
            return "ok"
        for i, s in enumerate(cfg().statuses):
            if s.slug == slug:
                return str(min(i, 4))
        return "4"

    def slack_url(inc) -> str | None:
        return f"https://slack.com/app_redirect?channel={inc.channel_id}" if inc.channel_id else None

    env.filters.update(local=local, ago=ago, person=people.name, initials=initials, tone=tone,
                       readable=lambda text: retro.readable(text, people.name))
    env.globals.update(
        version=__version__, sev_rank=sev_rank, dur=dur, status_tone=status_tone, slack_url=slack_url,
        sev_short=lambda s: name_of(cfg().severity, s).split(" - ")[0].split(" – ")[0][:12],
        sev_name=lambda s: name_of(cfg().severity, s), status_name=lambda s: name_of(cfg().status, s),
        type_name=lambda s: name_of(cfg().incident_type, s), ident=lambda inc: f"{cfg().identifier_prefix}-{inc.id}",
    )

    def render(request: Request, view: View | None, template: str, status: int = 200, **ctx) -> HTMLResponse:
        messages = flashes.pop(view.session.id, []) if view else []
        nav_open = sum(1 for i in repo.list_incidents(state="open", limit=500) if can_see(view, i)) if view else 0
        secret = shown_secrets.pop(view.session.id, None) if view else None
        html = env.get_template(template).render(
            request=request, view=view, user=view.user if view else None, csrf=view.session.csrf if view else "",
            config=cfg(), path=request.url.path, flashes=messages, secret=secret, now=clock(), nav_open=nav_open,
            managed=cfg().managed_by if cfg().managed_by.git else None,
            **ctx)
        return HTMLResponse(html, status_code=status)

    def csv_safe(cell):
        """Never let a cell start a spreadsheet formula (and leave empty cells empty)."""
        return "'" + str(cell) if str(cell).startswith(("=", "+", "-", "@")) else cell

    def flash(view: View, text: str, kind: str = "ok") -> None:
        flashes.setdefault(view.session.id, []).append((kind, text))

    def back(url: str) -> RedirectResponse:
        return RedirectResponse(url, status_code=303)

    # ---- auth plumbing ------------------------------------------------------------------

    @app.exception_handler(_Redirect)
    async def _redirect(request: Request, exc: _Redirect):
        return RedirectResponse(exc.url, status_code=303)

    def authenticate(request: Request, role: str) -> View:
        user, session = auth.lookup_session(repo, request.cookies.get(COOKIE), now=clock())
        if user is None:
            target = request.url.path + (f"?{request.url.query}" if request.url.query else "")
            raise _Redirect("/login?next=" + quote(target, safe=""))
        view = View(user, session)
        if not view.can(role):
            audit.record(view.who, "web.denied", request.url.path, ip=client_ip(request), outcome="denied")
            raise HTTPException(403, "Your account cannot do that.")
        return view

    def client_ip(request: Request) -> str:
        return request.client.host if request.client else ""

    def page(path: str, role: str = "viewer"):
        def deco(fn):
            def endpoint(request: Request):
                return fn(request, authenticate(request, role), **request.path_params)
            app.add_api_route(path, endpoint, methods=["GET"], include_in_schema=False)
            return fn
        return deco

    def same_origin(request: Request) -> bool:
        origin = request.headers.get("origin") or request.headers.get("referer")
        if not origin:
            return True  # not sent by every client; the CSRF token still protects the session
        return urlsplit(origin).netloc == request.headers.get("host", "")

    def action(path: str, role: str):
        def deco(fn):
            async def endpoint(request: Request):
                form = await request.form()
                view = await run_in_threadpool(authenticate, request, role)
                ip = client_ip(request)
                if not (same_origin(request)
                        and hmac.compare_digest(str(form.get("csrf", "")), view.session.csrf)):
                    audit.record(view.who, "web.post", request.url.path, ip=ip, outcome="denied",
                                 detail={"reason": "csrf"})
                    raise HTTPException(403, "The form expired. Go back, reload the page and try again.")
                response = await run_in_threadpool(fn, request, view, form, **request.path_params)
                fields = sorted(k for k in form.keys() if k not in ("csrf", "password", "current", "new", "text"))
                audit.record(view.who, "web.post", request.url.path, ip=ip,
                             outcome="ok" if response.status_code < 400 else "failed", detail={"fields": fields})
                return response
            app.add_api_route(path, endpoint, methods=["POST"], include_in_schema=False)
            return fn
        return deco

    def secure_cookie(request: Request) -> bool:
        public = cfg().web.public_url or ""
        return request.url.scheme == "https" or public.startswith("https://")

    def safe_next(target: str | None) -> str:
        target = target or "/"
        return target if target.startswith("/") and not target.startswith("//") and "\\" not in target else "/"

    @app.get("/login", include_in_schema=False)
    def login_page(request: Request, next: str = "/"):
        html = env.get_template("login.html").render(
            next=safe_next(next), error=None, no_users=not repo.users(), config=cfg(), version=__version__)
        return HTMLResponse(html)

    @app.post("/login", include_in_schema=False)
    async def login(request: Request):
        form = await request.form()
        username = str(form.get("username", "")).strip().lower()[:64]
        password = str(form.get("password", ""))[:1024]
        target = safe_next(str(form.get("next", "/")))
        address = request.client.host if request.client else "?"

        def attempt():
            if not same_origin(request):
                return None, "Sign-in must come from this site."
            if not cfg().web.password_login:
                return None, "Password sign-in is turned off. Use single sign-on."
            if throttle.blocked(username, address):
                return None, "Too many failed attempts. Wait 15 minutes and try again."
            user = repo.user_by_name(username)
            if user is None or user.disabled or not auth.check_password(password, user.password_hash):
                throttle.failed(username, address)
                audit.record(f"web:{username}", "login.password", ip=address, outcome="failed")
                return None, "Wrong user name or password."
            throttle.succeeded(username, address)
            audit.record(f"web:{username}", "login.password", ip=address)
            return auth.start_session(repo, user, now=clock(), hours=cfg().web.session_hours), None

        token, error = await run_in_threadpool(attempt)
        if error:
            html = env.get_template("login.html").render(next=target, error=error, no_users=False, config=cfg(),
                                                          version=__version__)
            return HTMLResponse(html, status_code=401)
        return signed_in(request, token, target)

    def signed_in(request: Request, token: str, target: str):
        resp = back(target)
        resp.set_cookie(COOKIE, token, httponly=True, samesite="lax", secure=secure_cookie(request),
                        max_age=cfg().web.session_hours * 3600, path="/")
        return resp

    # ---- single sign-on ---------------------------------------------------------------------

    def sso_client():
        from ..sso import OidcClient, SsoError

        settings = cfg().web.sso
        if settings is None:
            raise SsoError("Single sign-on is not set up.")
        secret = runtime.env.get(settings.client_secret_env)
        if not secret:
            raise SsoError(f"Set {settings.client_secret_env} in .env and restart FirstResponder.")
        cache_key = (settings, secret)
        if cache_key not in sso_clients:
            sso_clients.clear()
            sso_clients[cache_key] = OidcClient(settings, client_secret=secret,
                                                redirect_uri=f"{cfg().web.public_url}/auth/callback",
                                                session=sso_session, clock=lambda: clock().timestamp())
        return sso_clients[cache_key]

    def login_error(message: str, status: int = 400) -> HTMLResponse:
        html = env.get_template("login.html").render(next="/", error=message, no_users=False, config=cfg(),
                                                      version=__version__)
        return HTMLResponse(html, status_code=status)

    @app.get("/login/sso", include_in_schema=False)
    def sso_start(request: Request, next: str = "/"):
        from ..sso import SsoError

        try:
            url, state = sso_client().start(safe_next(next))
        except SsoError as exc:
            return login_error(str(exc), 503)
        resp = RedirectResponse(url, status_code=303)
        resp.set_cookie("fr_sso", state, httponly=True, samesite="lax", secure=secure_cookie(request),
                        max_age=600, path="/auth/callback")
        return resp

    @app.get("/auth/callback", include_in_schema=False)
    def sso_callback(request: Request, code: str | None = None, state: str | None = None,
                     error: str | None = None):
        from ..sso import SsoError

        ip = client_ip(request)
        try:
            identity, target = sso_client().finish(code=code, state=state, cookie_state=request.cookies.get("fr_sso"),
                                                   error=error)
            user = provision(identity)
        except SsoError as exc:
            audit.record("sso:unknown", "login.sso", ip=ip, outcome="failed", detail={"reason": str(exc)})
            return login_error(str(exc), 401)
        audit.record(f"web:{user.username}", "login.sso", ip=ip, detail={"email": identity.email})
        resp = signed_in(request, auth.start_session(repo, user, now=clock(), hours=cfg().web.session_hours),
                         target)
        resp.delete_cookie("fr_sso", path="/auth/callback")
        return resp

    def provision(identity):
        """The account for an SSO identity, created on first sign-in."""
        from ..sso import SsoError

        settings = cfg().web.sso
        user = repo.user_by_sso(identity.subject)
        role_floor = "admin" if identity.email in settings.admins else None
        if user is None:
            base = re.sub(r"[^a-z0-9._-]", "-", identity.email.split("@")[0].lower()).strip("-.") or "user"
            name, n = base[:28], 1
            while repo.user_by_name(name) is not None:
                n += 1
                name = f"{base[:26]}-{n}"
            user = repo.add_sso_user(username=name, email=identity.email, subject=identity.subject,
                                     slack_user_id=identity.slack_user_id, role=role_floor or settings.default_role,
                                     at=clock())
            audit.record(f"web:{name}", "user.created", name, detail={"via": "sso", "role": user.role})
        if user.disabled:
            raise SsoError("Your FirstResponder account is disabled. Ask an admin.")
        changes = {}
        if role_floor and user.role != "admin":
            changes["role"] = "admin"
        if identity.slack_user_id and user.slack_user_id != identity.slack_user_id:
            changes["slack_user_id"] = identity.slack_user_id
        if user.email != identity.email:
            changes["email"] = identity.email
        return repo.update_user(user.id, **changes) if changes else user

    @action("/logout", "viewer")
    def logout(request, view, form):
        auth.end_session(repo, request.cookies.get(COOKIE))
        resp = back("/login")
        resp.delete_cookie(COOKIE, path="/")
        return resp

    # ---- incidents ------------------------------------------------------------------------

    def can_see(view: View, inc) -> bool:
        """Private incidents: admins, and people involved in it (matched by Slack user, after Sign in with Slack)."""
        if inc is None:
            return False
        if not inc.is_private or view.can("admin"):
            return True
        me = getattr(view.user, "slack_user_id", None)
        if not me:
            return False
        involved = {inc.declared_by, inc.lead_id, *repo.roles(inc.id).values(),
                    *(t.assignee for t in repo.tasks(inc.id))}
        return me in involved

    def all_incidents(view: View | None = None):
        rows = repo.list_incidents(limit=5000)
        return rows if view is None else [i for i in rows if can_see(view, i)]

    @page("/")
    def dashboard(request, view):
        now = clock()
        incidents = all_incidents(view)
        visible_ids = {i.id for i in incidents}
        open_ = sorted([i for i in incidents if i.is_open], key=lambda i: (sev_rank(i.severity_slug), -i.id))
        month = [i for i in incidents if i.created_at >= now - timedelta(days=30) and not i.is_drill]
        resolved = [i for i in month if i.resolved_at]
        mttr = None
        if resolved:
            mttr = sum(((i.resolved_at - i.created_at) for i in resolved), timedelta()) / len(resolved)
        open_tasks = [t for t in repo.tasks(state="open") if t.incident_id in visible_ids]
        overdue_tasks = [t for t in open_tasks if t.due_at and t.due_at < now]
        stats = {
            "open": len(open_), "month": len(month), "mttr": dur(now - mttr, now) if mttr else "–",
            "open_tasks": len(open_tasks), "overdue_tasks": len(overdue_tasks),
            "late_updates": sum(1 for i in open_ if i.next_update_at and i.next_update_at < now),
        }
        by_sev = [(s, sum(1 for i in month if i.severity_slug == s.slug)) for s in cfg().severities]
        recent = [i for i in incidents if not i.is_open][:6]
        before = [i for i in incidents if now - timedelta(days=60) <= i.created_at < now - timedelta(days=30)]
        stats["month_delta"] = len(month) - len(before)
        # incidents declared per week, last 12 weeks (local weeks starting Monday)
        today = now.astimezone(cfg().tz).date()
        start = today - timedelta(days=today.weekday()) - timedelta(weeks=11)
        weeks = []
        for w in range(12):
            first = start + timedelta(weeks=w)
            count = sum(1 for i in incidents if first <= i.created_at.astimezone(cfg().tz).date() < first + timedelta(days=7))
            weeks.append({"label": first.strftime("%b %d"), "count": count})
        chart = bar_chart(weeks)
        spark = sparkline([w["count"] for w in weeks])
        attention = []
        for inc in open_:
            if inc.next_update_at and inc.next_update_at < now:
                attention.append({"inc": inc, "what": "Update overdue", "since": inc.next_update_at})
        by_id = {i.id: i for i in incidents}
        for t in overdue_tasks:
            if t.incident_id in by_id:
                attention.append({"inc": by_id[t.incident_id], "what": f"Task overdue: {t.title}", "since": t.due_at})
        attention.sort(key=lambda a: a["since"])
        return render(request, view, "dashboard.html", open_incidents=open_, stats=stats, by_sev=by_sev,
                      recent=recent, my_tasks=open_tasks[:8], task_incidents=by_id, weeks=weeks, chart=chart, spark=spark,
                      attention=attention[:6],
                      sev_max=max([n for _, n in by_sev] + [1]), **getting_started_ctx(view))

    # ---- Getting started checklist (admins, until it is done or dismissed) ----------------------------

    members_cache: dict = {}

    def slack_members() -> list[dict]:
        """Workspace members for pickers, cached for ten minutes."""
        from ..onboarding import slack_members as fetch

        hit = members_cache.get("members")
        if hit and hit[0] > time.monotonic():
            return hit[1]
        members = fetch(lambda _token: service.slack, "") if service.slack is not None else []
        members_cache["members"] = (time.monotonic() + 600, members)
        return members

    def settings_untouched() -> bool:
        """No one has changed the settings yet (only the starter, as written at setup)."""
        return not [r for r in repo.revisions(limit=20) if r.actor != "(file)"] and \
            not [i for i in repo.list_incidents(limit=50) if not i.is_drill]

    def getting_started_ctx(view) -> dict:
        from ..onboarding import getting_started

        if not view.can("admin") or repo.get_state("onboarding.dismissed"):
            return {}
        items = getting_started(cfg(), repo, list(runtime.engine.workflows) if runtime.engine else [])
        practice = next(i for i in items if i["key"] == "practice")
        return {"checklist": items, "checklist_done": sum(1 for i in items if i["done"]),
                "members": slack_members() if not practice["done"] else [],
                "linked_slack": view.user.slack_user_id if view.user else None,
                "template_switch": settings_untouched() and repo.get_state("onboarding.template") != "security"}

    @action("/getting-started/practice", "admin")
    def gs_practice(request, view, form):
        from ..onboarding import practice_declaration, send_welcome

        lead = str(form.get("lead", ""))
        if lead not in {m["id"] for m in slack_members()}:
            flash(view, "Choose who leads the practice incident.", "error")
            return back("/")
        try:
            inc = service.declare(practice_declaration(cfg(), clock()), lead, actor=view.actor)
        except IncidentError as exc:
            flash(view, str(exc), "error")
            return back("/")
        if form.get("me") == "on" and view.user and not view.user.slack_user_id:
            repo.update_user(view.user.id, slack_user_id=lead)
            send_welcome(lambda _t: service.slack, "", lead, command=cfg().slash_command, team="",
                         web_url=cfg().web.public_url or "", username=view.user.username,
                         config_path=runtime.config_path, pack=repo.get_state("onboarding.template") or "general")
        channel = f" in #{inc.channel_name}" if inc.channel_name else ""
        flash(view, f"Practice incident started{channel}. Open Slack and try the buttons on the pinned card.")
        return back(f"/incidents/{inc.id}")

    @action("/getting-started/announce", "admin")
    def gs_announce(request, view, form):
        from ..service import slack_error

        if cfg().managed_by.git:
            flash(view, "Settings are managed in git: add announce_channel there.", "error")
            return back("/")
        channel = None
        for name in ("incidents", "incident-announcements", "incidents-feed"):
            try:
                channel = service.slack.conversations_create(name=name, is_private=False)["channel"]
                break
            except Exception as exc:
                if slack_error(exc) != "name_taken":
                    flash(view, f"Slack would not create the channel ({slack_error(exc)}).", "error")
                    return back("/")
        if channel is None:
            flash(view, "#incidents and its alternatives are taken. Set announce_channel under Settings → General.",
                  "error")
            return back("/")

        def change(doc):
            doc["announce_channel"] = channel["id"]
        if save(view, change, f"Created #{channel['name']} for incident announcements",
                f"Created #{channel['name']}. Invite your team to it in Slack.", "/") is None:
            return back("/")
        try:
            service.slack.chat_postMessage(channel=channel["id"], text=(
                ":wave: This channel gets a short notice whenever an incident is declared: its number, type and "
                "severity, never private details. Each incident gets its own channel; join it from here."))
        except Exception:
            pass
        return back("/")

    @action("/getting-started/types", "admin")
    def gs_types(request, view, form):
        repo.set_state("onboarding.types_reviewed", True, clock())
        return back("/")

    @action("/getting-started/security-template", "admin")
    def gs_security(request, view, form):
        from ..onboarding import starter_text, starter_workflows

        if not settings_untouched():
            flash(view, "The settings have been changed since setup, so the template was not applied. Add the "
                        "security incident types under Settings → Incident types instead.", "error")
            return back("/")
        api = cfg().api
        text = starter_text("security", timezone=cfg().timezone, port=api.port, host=api.host)
        try:
            store.save_text(text, view.actor, "Switched to the security team template")
            existing = set(store.workflow_files())
            for name, wf_text in starter_workflows("security").items():
                if name not in existing:
                    store.save_workflow(name, wf_text, view.actor, "Security team template")
        except (ConfigError, WorkflowError) as exc:
            flash(view, f"Could not apply the template: {exc}", "error")
            return back("/")
        repo.set_state("onboarding.template", "security", clock())
        flash(view, "Switched to the security team template: phishing, compromised account, ransomware and data "
                    "breach types, a Legal role, breach and materiality forms.")
        return back("/settings/types")

    @action("/getting-started/dismiss", "admin")
    def gs_dismiss(request, view, form):
        repo.set_state("onboarding.dismissed", form.get("show") != "1", clock())
        return back("/")

    def sparkline(values: list[int], width: int = 88, height: int = 30) -> dict:
        top = max(values + [1])
        step = width / max(len(values) - 1, 1)
        pts = [(i * step, height - 2 - (height - 4) * v / top) for i, v in enumerate(values)]
        line = "M" + " L".join(f"{x:.1f},{y:.1f}" for x, y in pts)
        return {"line": line, "area": f"{line} L{width},{height} L0,{height} Z", "width": width, "height": height}

    def bar_chart(points: list[dict], width: int = 640, height: int = 170) -> dict:
        """SVG geometry for a single-series bar chart: thin bars, 4px rounded tops on a
        baseline, a light grid at whole-number ticks, labels on alternate bars."""
        left, top, bottom = 26, 12, 22
        plot_h = height - top - bottom
        top_value = max([p["count"] for p in points] + [1])
        step = max(1, -(-top_value // 4))           # at most ~4 grid lines, whole numbers
        ceiling = step * -(-top_value // step)
        slot = (width - left) / max(len(points), 1)
        bar_w = min(28.0, slot * 0.56)
        base = top + plot_h
        bars = []
        for i, p in enumerate(points):
            x = left + slot * i + (slot - bar_w) / 2
            h = plot_h * p["count"] / ceiling
            y = base - h
            r = min(4.0, h, bar_w / 2)
            path = (f"M{x:.1f},{base:.1f} V{y + r:.1f} Q{x:.1f},{y:.1f} {x + r:.1f},{y:.1f} "
                    f"H{x + bar_w - r:.1f} Q{x + bar_w:.1f},{y:.1f} {x + bar_w:.1f},{y + r:.1f} V{base:.1f} Z") if h else ""
            bars.append({**p, "path": path, "cx": x + bar_w / 2, "y": y, "slot_x": left + slot * i, "slot_w": slot,
                         "show_label": i % 2 == (len(points) - 1) % 2})
        ticks = [{"value": v, "y": base - plot_h * v / ceiling} for v in range(0, ceiling + 1, step)]
        return {"width": width, "height": height, "bars": bars, "ticks": ticks, "left": left, "base": base,
                "top": top, "total": sum(p["count"] for p in points)}

    # ---- metrics -----------------------------------------------------------------------------------

    def metric_chart(labels: list[str], values: list, ceiling: float, ticks: list[tuple[float, str]],
                     width: int = 560, height: int = 200) -> dict:
        """SVG geometry for a single-series bar chart with any scale: thin bars with 4px
        rounded tops on the baseline, a light grid, every k-th label so they never collide."""
        left, top, bottom = 40, 14, 22
        plot_h = height - top - bottom
        n = max(len(values), 1)
        slot = (width - left) / n
        bar_w = min(28.0, slot * 0.56)
        base = top + plot_h
        every = max(1, -(-n // 7))
        bars = []
        for i, (label, v) in enumerate(zip(labels, values)):
            x = left + slot * i + (slot - bar_w) / 2
            h = plot_h * (v or 0) / ceiling if ceiling else 0
            y = base - h
            r = min(4.0, h, bar_w / 2)
            path = (f"M{x:.1f},{base:.1f} V{y + r:.1f} Q{x:.1f},{y:.1f} {x + r:.1f},{y:.1f} "
                    f"H{x + bar_w - r:.1f} Q{x + bar_w:.1f},{y:.1f} {x + bar_w:.1f},{y + r:.1f} V{base:.1f} Z") if h > 0 else ""
            bars.append({"label": label, "value": v, "path": path, "cx": x + bar_w / 2, "y": y,
                         "slot_x": left + slot * i, "slot_w": slot, "show_label": i % every == (n - 1) % every})
        return {"width": width, "height": height, "bars": bars, "left": left, "base": base, "top": top,
                "ticks": [{"label": lab, "y": base - plot_h * v / ceiling} for v, lab in ticks] if ceiling else []}

    def nice_step(raw: float) -> float:
        import math

        if raw <= 0:
            return 1
        mag = 10 ** math.floor(math.log10(raw))
        return next(m * mag for m in (1, 2, 2.5, 5, 10) if m * mag >= raw)

    def count_chart(series: list[dict]) -> dict:
        top_value = max([p["count"] for p in series] + [1])
        step = max(1, -(-top_value // 4))
        ceiling = step * -(-top_value // step)
        return metric_chart([p["label"] for p in series], [p["count"] for p in series], ceiling,
                            [(v, str(v)) for v in range(0, ceiling + 1, step)])

    def duration_chart(series: list[dict]) -> dict:
        values = [p["ttr_median"] for p in series]
        top_value = max([v for v in values if v] + [0])
        unit, suffix = (60, "m") if top_value <= 2 * 3600 else (3600, "h") if top_value <= 72 * 3600 else (86400, "d")
        scaled = top_value / unit or 1
        step = nice_step(scaled / 4)
        ceiling = step * -(-scaled // step)
        ticks, v = [], 0.0
        while v <= ceiling + 1e-9:
            ticks.append((v * unit, f"{v:g}{suffix}"))
            v += step
        return metric_chart([p["label"] for p in series], values, ceiling * unit, ticks)

    def secs(value) -> str:
        from ..messages import duration

        return "–" if value is None else duration(timedelta(seconds=value))

    def metrics_inputs(view: View | None):
        from .. import events as ev
        from ..metrics import Inputs

        incs = all_incidents(view)
        ids = {i.id for i in incs}
        return Inputs(incidents=incs,
                      tasks=[t for t in repo.tasks(limit=1_000_000) if t.incident_id in ids],
                      retros=[r for r in repo.retros() if r.incident_id in ids],
                      first_update={k: v for k, v in repo.first_timeline_at("update").items() if k in ids},
                      overdue=repo.incidents_with_event(ev.UPDATE_OVERDUE) & ids)

    def metrics_params(request) -> tuple[int, str, str]:
        from ..metrics import PERIODS

        q = request.query_params
        try:
            days = int(q.get("days", 90))
        except ValueError:
            days = 90
        days = days if days in PERIODS else 90
        type_ = q.get("type", "") if cfg().incident_type(q.get("type", "")) else ""
        sev = q.get("severity", "") if q.get("severity", "") in {s.slug for s in cfg().severities} else ""
        return days, type_, sev

    @page("/metrics")
    def metrics_page(request, view):
        from .. import metrics as m

        days, type_, sev = metrics_params(request)
        result = m.compute(metrics_inputs(view), now=clock(), days=days, config=cfg(), type_slug=type_, severity=sev)
        return render(request, view, "metrics.html", m=result, h=result["headline"], periods=m.PERIODS,
                      counts=count_chart(result["series"]), ttr=duration_chart(result["series"]), secs=secs,
                      sev_max=max([r["count"] for r in result["by_severity"]] + [1]),
                      query=f"days={days}&type={type_}&severity={sev}")

    @page("/metrics.csv")
    def metrics_csv(request, view):
        import csv
        import io

        from .. import metrics as m

        days, type_, sev = metrics_params(request)
        buf = io.StringIO()
        out = csv.writer(buf)
        rows = list(m.incident_rows(metrics_inputs(view), now=clock(), days=days, config=cfg(), type_slug=type_,
                                    severity=sev))
        header = ["incident", "type", "severity", "status", "declared_at", "resolved_at", "time_to_resolve_minutes",
                  "time_to_first_update_minutes", "update_ever_overdue", "tasks", "tasks_done", "runbooks",
                  "retrospective"]
        out.writerow(header)
        for row in rows:
            out.writerow([csv_safe(row[k]) for k in header])
        audit.record(view.who, "metrics.export", ip=client_ip(request), detail={"days": days})
        return PlainTextResponse(buf.getvalue(), media_type="text/csv; charset=utf-8",
                                 headers={"Content-Disposition": f'attachment; filename="firstresponder-metrics-{days}d.csv"'})

    @page("/incidents")
    def incidents(request, view):
        q = request.query_params
        state, type_, sev, text = q.get("state", "all"), q.get("type", ""), q.get("severity", ""), q.get("q", "")
        rows = all_incidents(view)
        counts = {"all": len(rows), "open": sum(1 for i in rows if i.is_open)}
        counts["resolved"] = counts["all"] - counts["open"]
        if state == "open":
            rows = [i for i in rows if i.is_open]
        elif state == "resolved":
            rows = [i for i in rows if not i.is_open]
        if type_:
            rows = [i for i in rows if i.type_slug == type_]
        if sev:
            rows = [i for i in rows if i.severity_slug == sev]
        if text:
            needle = text.lower()
            rows = [i for i in rows if needle in i.name.lower() or needle in (i.summary or "").lower()
                    or needle == f"{cfg().identifier_prefix}-{i.id}".lower()]
        return render(request, view, "incidents.html", rows=rows[:500], total=len(rows), counts=counts,
                      filters={"state": state, "type": type_, "severity": sev, "q": text})

    def load(incident_id: int, view: View):
        inc = repo.get(incident_id)
        if not can_see(view, inc):
            raise HTTPException(404, "No such incident")
        return inc

    def field_rows(inc):
        from ..fields import active_fields, plain

        values = inc.custom_fields or {}
        out = []
        for f in active_fields(cfg().custom_fields, inc.type_slug, inc.severity_slug, values):
            value = values.get(f.slug)
            if value in (None, "", []):
                continue
            if f.type == "user":
                value = people.name(value)
            elif f.type == "multi_user":
                value = ", ".join(people.name(u) for u in value)
            elif f.type == "datetime":
                value = local(datetime.fromisoformat(value.replace("Z", "+00:00")), "%Y-%m-%d %H:%M %Z")
            else:
                value = plain(value)
            out.append((f.name, value))
        return out

    @page("/incidents/{incident_id:int}")
    def incident(request, view, incident_id: int):
        inc = load(incident_id, view)
        roles = repo.roles(inc.id)
        tab = request.query_params.get("tab", "overview")
        audit.record(view.who, "incident.view", f"{cfg().identifier_prefix}-{inc.id}", ip=client_ip(request),
                     detail={"tab": tab})
        timeline = repo.events(inc.id)
        days = []
        for e in timeline:
            label = local(e.at, "%A, %B %d")
            if not days or days[-1][0] != label:
                days.append((label, []))
            days[-1][1].append(e)
        ctx = dict(inc=inc, tab=tab, roles=[(r.name, roles.get(r.slug)) for r in cfg().roles],
                   fields=field_rows(inc), tasks=repo.tasks(inc.id), timeline=timeline, days=days,
                   runs=repo.runs(incident_id=inc.id, limit=50), itype=cfg().incident_type(inc.type_slug),
                   runbook_count=len(repo.runbooks_attached(inc.id)))
        if tab == "runbooks":
            ctx["runbooks"] = runbook_flow().progress(inc.id)
            ctx["runbooks_available"] = runbook_flow().available(inc)
        if tab == "forms":
            from ..fields import plain

            by_slug = {f.slug: f for f in cfg().custom_fields}
            titles = {f.id: f.title for f in cfg().forms}
            ctx["forms_applicable"] = [f for f in cfg().forms if f.applies(inc)]
            ctx["form_requests"] = [(r, titles.get(r.form_id, r.form_id)) for r in repo.form_requests(inc.id)]
            ctx["form_submissions"] = [
                (s, titles.get(s.form_id, s.form_id),
                 [(by_slug[k].name if k in by_slug else k, plain(v)) for k, v in (s.answers or {}).items()])
                for s in reversed(repo.form_submissions(inc.id))]
        if tab == "retro":
            ctx["retro"] = build_retro(inc)
            ctx["retro_row"] = repo.retro_for(inc.id)
            ctx["retro_responses"] = repo.retro_responses(ctx["retro_row"].id) if ctx["retro_row"] else []
        return render(request, view, "incident.html", **ctx)

    def build_retro(inc) -> str:
        r = repo.retro_for(inc.id)
        return retro.build(inc, config=cfg(), roles=repo.roles(inc.id), events=repo.events(inc.id),
                           tasks=repo.tasks(inc.id), person=lambda u: people.name(u) or "unassigned", now=clock(),
                           retro=r, responses=repo.retro_responses(r.id) if r else ())

    @page("/incidents/{incident_id:int}/retro.md")
    def retro_download(request, view, incident_id: int):
        inc = load(incident_id, view)
        name = f"{cfg().identifier_prefix}-{inc.id}-retrospective.md"
        audit.record(view.who, "incident.export", f"{cfg().identifier_prefix}-{inc.id}", ip=client_ip(request))
        return PlainTextResponse(build_retro(inc), media_type="text/markdown; charset=utf-8",
                                 headers={"Content-Disposition": f'attachment; filename="{name}"'})

    @action("/incidents/{incident_id:int}/notes", "responder")
    def add_note(request, view, form, incident_id: int):
        text = str(form.get("text", "")).strip()[:4000]
        if text:
            service.add_note(load(incident_id, view).id, text, view.actor)
            flash(view, "Note added to the timeline.")
        return back(f"/incidents/{incident_id}?tab=timeline")

    def parse_due(raw: str):
        raw = (raw or "").strip()
        if not raw:
            return None
        try:
            return datetime.fromisoformat(raw).replace(hour=17, minute=0, tzinfo=cfg().tz)
        except ValueError:
            return None

    @action("/incidents/{incident_id:int}/tasks", "responder")
    def add_task(request, view, form, incident_id: int):
        assignee = str(form.get("assignee", "")).strip() or None
        if assignee and not _SLACK_USER.match(assignee):
            flash(view, "The owner must be a Slack user ID such as U0123ABCD.", "error")
            return back(f"/incidents/{incident_id}?tab=tasks")
        try:
            service.add_task(load(incident_id, view).id, str(form.get("title", "")), view.actor, assignee=assignee,
                             due_at=parse_due(str(form.get("due", ""))))
            flash(view, "Task added. It was posted in the incident channel too.")
        except IncidentError as exc:
            flash(view, str(exc), "error")
        return back(f"/incidents/{incident_id}?tab=tasks")

    def runbook_flow():
        from ..runbooks import RunbookFlow

        return service.runbooks or RunbookFlow(service)

    @action("/incidents/{incident_id:int}/runbooks", "responder")
    def attach_runbook(request, view, form, incident_id: int):
        try:
            tasks = runbook_flow().attach(load(incident_id, view).id, str(form.get("runbook", "")), view.actor)
            flash(view, f"Runbook attached: {len(tasks)} steps added. The checklist was posted in the incident channel.")
        except IncidentError as exc:
            flash(view, str(exc), "error")
        return back(f"/incidents/{incident_id}?tab=runbooks")

    @action("/tasks/{task_id:int}/done", "responder")
    def task_done(request, view, form, task_id: int):
        task = repo.task(task_id)
        if task is None or not can_see(view, repo.get(task.incident_id)):
            raise HTTPException(404, "No such task")
        try:
            task = service.set_task_done(task_id, form.get("done") == "1", view.actor)
        except IncidentError as exc:
            flash(view, str(exc), "error")
            return back("/tasks")
        return back(safe_next(str(form.get("next") or f"/incidents/{task.incident_id}?tab=tasks")))

    @page("/tasks")
    def tasks(request, view):
        state = request.query_params.get("state", "open")
        incidents_by_id = {i.id: i for i in all_incidents(view)}
        rows = [t for t in repo.tasks(state=state if state in ("open", "done", "all") else "open", limit=2000)
                if t.incident_id in incidents_by_id]
        return render(request, view, "tasks.html", rows=rows, state=state, incidents=incidents_by_id)

    @page("/runs")
    def runs(request, view):
        visible = {i.id for i in all_incidents(view)}
        rows = [r for r in repo.runs(limit=200) if r.incident_id is None or r.incident_id in visible]
        return render(request, view, "runs.html", rows=rows)

    @action("/runs/{run_id:int}/cancel", "responder")
    def cancel_run(request, view, form, run_id: int):
        run = repo.get_run(run_id)
        if run is None or (run.incident_id is not None and not can_see(view, repo.get(run.incident_id))):
            raise HTTPException(404, "No such workflow run")
        if engine().cancel(run_id, view.actor):
            flash(view, "Cancelled the run.")
        else:
            flash(view, "Only a waiting run can be cancelled; this one is running or has finished.", "error")
        return back(f"/incidents/{run.incident_id}?tab=workflows" if run.incident_id else "/runs")

    @action("/runs/{run_id:int}/resolve", "responder")
    def resolve_run(request, view, form, run_id: int):
        run = repo.get_run(run_id)
        if run is None or (run.incident_id is not None and not can_see(view, repo.get(run.incident_id))):
            raise HTTPException(404, "No such workflow run")
        try:
            flash(view, engine().resolve(run_id, str(form.get("decision", "")), view.actor))
        except ValueError as exc:
            flash(view, str(exc), "error")
        return back(f"/incidents/{run.incident_id}?tab=workflows" if run.incident_id else "/runs")

    @page("/account")
    def account(request, view):
        return render(request, view, "account.html")

    @action("/account/password", "viewer")
    def change_password(request, view, form):
        user = repo.user(view.user.id)
        if not auth.check_password(str(form.get("current", "")), user.password_hash):
            flash(view, "Your current password is not right.", "error")
            return back("/account")
        try:
            auth.set_password(repo, user, str(form.get("new", "")))
        except auth.AuthError as exc:
            flash(view, str(exc), "error")
            return back("/account")
        resp = back("/login")
        resp.delete_cookie(COOKIE, path="/")
        return resp

    # ---- settings: helpers -------------------------------------------------------------------

    def save(view: View, change, summary: str, ok: str, url: str) -> Response | None:
        """Apply change(doc); on success flash and redirect, on failure return None and flash the error."""
        try:
            notes = store.edit(change, view.actor, summary)
        except ConfigError as exc:
            flash(view, str(exc), "error")
            return None
        flash(view, ok)
        for note in notes:
            flash(view, note, "warn")
        return back(url)

    def lines(raw) -> list[str]:
        return [x.strip() for x in str(raw or "").replace(",", "\n").splitlines() if x.strip()]

    def rows(form, *names) -> list[dict]:
        cols = {n: form.getlist(n) for n in names}
        count = max((len(v) for v in cols.values()), default=0)
        out = []
        for i in range(count):
            row = {n: str(cols[n][i]).strip() if i < len(cols[n]) else "" for n in names}
            if any(row.values()):
                out.append(row)
        return out

    def set_path(doc, dotted: str, value) -> None:
        from ruamel.yaml.comments import CommentedMap

        keys = dotted.split(".")
        node = doc
        for key in keys[:-1]:
            if not isinstance(node.get(key), dict):
                if value is None:
                    return
                node[key] = CommentedMap()
            node = node[key]
        if value is None:
            node.pop(keys[-1], None)
        else:
            node[keys[-1]] = value

    def used_slugs(attr: str, only_open: bool = False) -> dict[str, str]:
        out: dict[str, str] = {}
        for inc in all_incidents():
            if only_open and not inc.is_open:
                continue
            out.setdefault(getattr(inc, attr), f"{cfg().identifier_prefix}-{inc.id}")
        return out

    def settings_page(request, view, template, **ctx):
        name = template.split("/")[-1].split(".")[0]
        return render(request, view, template, section={"type": "types", "field": "fields"}.get(name, name), **ctx)

    # ---- settings: general -------------------------------------------------------------------

    GENERAL = [
        ("Incidents", [
            ("identifier_prefix", "text", "Incident ID prefix", "Incidents are numbered PREFIX-1, PREFIX-2 …"),
            ("default_incident_type", "type", "Default incident type", "Preselected on the declare form."),
            ("default_next_update_minutes", "int", "Next update due after (minutes)",
             "The default for the next update time on the declare and update forms."),
            ("reminder_minutes_before", "int0", "Reminder (minutes before the update is due)",
             "0 posts the reminder when the update is due."),
        ]),
        ("Slack channel", [
            ("channel.prefix", "text", "Channel name prefix", "Channels are named prefix-date-type-name."),
            ("channel.date_format", "text", "Date format in the channel name", "strftime format, e.g. %Y-%m-%d"),
            ("channel.timezone", "tz", "Time zone", "Used for the date in channel names and in this web UI."),
            ("channel.private", "bool", "Private channels", "Recommended for security incidents."),
            ("channel.set_topic", "bool", "Keep the channel topic and description up to date",
             "Shows severity and status in the channel header."),
            ("pin_kickoff_message", "bool", "Pin the incident card", "The card is kept up to date either way."),
            ("announce_channel", "channel", "Announcement channel ID",
             "Optional, e.g. C0123456789. Gets the ID, type and severity only, never names or summaries."),
            ("slash_command", "text", "Slash command",
             "Must match the Slack app; changing it needs a restart and a Slack app change."),
        ]),
        ("Zoom", [
            ("zoom.enabled", "bool", "Create a Zoom bridge for each incident",
             "Needs ZOOM_ACCOUNT_ID, ZOOM_CLIENT_ID and ZOOM_CLIENT_SECRET in .env."),
            ("zoom.topic", "text", "Meeting topic", "{identifier}, {name} and {type} are filled in."),
        ]),
        ("Web UI", [
            ("web.public_url", "text", "Public URL",
             "Where people reach this web UI, e.g. https://firstresponder.example.com. Enables links from Slack."),
            ("web.session_hours", "int", "Sign-in lasts (hours)", ""),
        ]),
        ("Escalation and audit", [
            ("update_overdue_minutes", "int0", "Update overdue after (minutes)",
             "When an update is this late, FirstResponder says so in the channel and fires incident.update_overdue "
             "(use it in workflows to escalate)."),
            ("audit.file", "text", "Also write the audit log to this file",
             "Optional, e.g. audit.jsonl next to the config, for your SIEM to collect."),
            ("audit.log_views", "bool", "Record who opens which incident", ""),
        ]),
        ("Retrospectives", [
            ("retrospectives.ask_on_resolve", "bool", "Ask whether to run a retrospective when an incident is resolved",
             "Severities listed under retrospectives.required_for (Edit as YAML) start one automatically."),
            ("retrospectives.collect_hours", "int", "Input stays open for (hours)",
             "Then the answers are summarized into proposed follow-ups."),
            ("retrospectives.remind_after_hours", "int", "Remind people who have not answered after (hours)", ""),
        ]),
        ("AI assistance", [
            ("ai.provider", "choice:none,anthropic,bedrock", "Provider",
             "none turns it off. anthropic needs ANTHROPIC_API_KEY in .env; bedrock uses the host's AWS credentials."),
            ("ai.model", "text", "Model", "Default claude-opus-5-5."),
            ("ai.aws_region", "text", "AWS region (Bedrock)", "e.g. us-east-1"),
            ("ai.send_private_incidents", "bool", "Also use AI on private incidents", "Off by default."),
        ]),
    ]

    def general_values() -> dict:
        c = cfg()
        return {
            "identifier_prefix": c.identifier_prefix, "default_incident_type": c.default_incident_type or "",
            "default_next_update_minutes": c.default_next_update_minutes,
            "reminder_minutes_before": c.reminder_minutes_before, "channel.prefix": c.channel_prefix,
            "channel.date_format": c.channel_date_format, "channel.timezone": c.timezone,
            "channel.private": c.private_channels, "channel.set_topic": c.set_channel_topic,
            "pin_kickoff_message": c.pin_kickoff_message, "announce_channel": c.announce_channel or "",
            "slash_command": c.slash_command, "zoom.enabled": c.zoom.enabled, "zoom.topic": c.zoom.topic,
            "web.public_url": c.web.public_url or "", "web.session_hours": c.web.session_hours,
            "update_overdue_minutes": c.update_overdue_minutes, "audit.file": c.audit.file or "",
            "audit.log_views": c.audit.log_views,
            "retrospectives.ask_on_resolve": c.retrospectives.ask_on_resolve,
            "retrospectives.collect_hours": c.retrospectives.collect_hours,
            "retrospectives.remind_after_hours": c.retrospectives.remind_after_hours,
            "ai.provider": c.ai.provider, "ai.model": c.ai.model, "ai.aws_region": c.ai.aws_region or "",
            "ai.send_private_incidents": c.ai.send_private_incidents,
        }

    @page("/settings", "admin")
    def settings_root(request, view):
        return back("/settings/general")

    @page("/settings/general", "admin")
    def general(request, view):
        return settings_page(request, view, "settings/general.html", groups=GENERAL, values=general_values(),
                             bookmarks=cfg().default_bookmarks, timezones=sorted(available_timezones()))

    @action("/settings/general", "admin")
    def save_general(request, view, form):
        def change(doc):
            for _, items in GENERAL:
                for key, kind, *_ in items:
                    raw = str(form.get(key, "")).strip()
                    if kind == "bool":
                        value = form.get(key) == "on"
                    elif kind in ("int", "int0"):
                        try:
                            value = int(raw) if raw else None
                        except ValueError:
                            raise ConfigError(f"{key} must be a whole number") from None
                    else:
                        value = raw or None
                    set_path(doc, key, value)
            links = [flow({"title": r["title"], "url": r["url"]}) for r in rows(form, "title", "url")]
            set_path(doc, "default_bookmarks", links or None)
        return save(view, change, "General settings", "Settings saved and applied.", "/settings/general") \
            or general(request, view)

    # ---- settings: severities, statuses, roles --------------------------------------------------

    @page("/settings/catalog", "admin")
    def catalog(request, view):
        c = cfg()
        return settings_page(request, view, "settings/catalog.html", lists=[
            ("severities", "Severities", "Most severe first. The emoji shows in Slack.", c.severities, True),
            ("statuses", "Statuses", "In the order an incident usually moves through them. "
             "Resolved is built in.", c.statuses, True),
            ("roles", "Roles", "Besides the built-in Incident Lead. At most 6.", c.roles, False),
        ])

    @action("/settings/catalog/{kind}", "admin")
    def save_catalog(request, view, form, kind: str):
        if kind not in ("severities", "statuses", "roles"):
            raise HTTPException(404)
        items = rows(form, "slug", "name", "emoji")
        new_slugs = {r["slug"] for r in items if r["slug"]}
        if kind == "severities":
            missing = {s: i for s, i in used_slugs("severity_slug").items() if s not in new_slugs}
        elif kind == "statuses":
            missing = {s: i for s, i in used_slugs("status_slug", only_open=True).items()
                       if s not in new_slugs and s != RESOLVED.slug}
        else:
            missing = {}
        if missing:
            flash(view, "Still in use, so they must stay: " + ", ".join(f"{s} ({i})" for s, i in missing.items())
                  + ". You can rename them; keep the slug.", "error")
            return back("/settings/catalog")

        def change(doc):
            out = []
            for r in items:
                entry = {"slug": r["slug"]} if r["slug"] else {}
                entry["name"] = r["name"]
                if kind != "roles" and r["emoji"]:
                    entry["emoji"] = r["emoji"] if r["emoji"].startswith(":") else f":{r['emoji'].strip(':')}:"
                out.append(flow(entry))
            doc[kind] = out
        return save(view, change, f"Edited {kind}", f"{kind.capitalize()} saved.", "/settings/catalog") \
            or back("/settings/catalog")

    # ---- settings: incident types ----------------------------------------------------------------

    @page("/settings/types", "admin")
    def types(request, view):
        counts = {}
        for inc in all_incidents():
            counts[inc.type_slug] = counts.get(inc.type_slug, 0) + 1
        return settings_page(request, view, "settings/types.html", types=cfg().incident_types, counts=counts)

    @page("/settings/types/{slug}", "admin")
    def type_page(request, view, slug: str):
        itype = None if slug == "new" else cfg().incident_type(slug)
        if slug != "new" and itype is None:
            raise HTTPException(404)
        members = slack_members()
        known = {m["id"] for m in members}
        others = [u for u in (itype.invite_users if itype else ()) if u not in known]
        return settings_page(request, view, "settings/type.html", t=itype, members=members, other_invites=others)

    @action("/settings/types/{slug}", "admin")
    def save_type(request, view, form, slug: str):
        from ruamel.yaml.comments import CommentedMap

        from ..naming import slugify

        new = slug == "new"
        key = slugify(str(form.get("slug", ""))) if new else slug
        if not key:
            flash(view, "Give the type a slug (letters and numbers).", "error")
            return back("/settings/types/new")

        def change(doc):
            types_ = doc.get("incident_types")
            if not isinstance(types_, dict):
                types_ = doc["incident_types"] = CommentedMap()
            if new and key in types_:
                raise ConfigError(f"There is already a type called {key}")
            spec = types_.get(key)
            if not isinstance(spec, dict):
                spec = types_[key] = CommentedMap()
            values = {
                "name": str(form.get("name", "")).strip() or None,
                "channel_slug": slugify(str(form.get("channel_slug", ""))) or None,
                "invite_users": list(dict.fromkeys([str(v) for v in form.getlist("invite_people")]
                                                   + lines(form.get("invite_users")))) or None,
                "invite_groups": lines(form.get("invite_groups")) or None,
                "bookmarks": [flow({"title": r["title"], "url": r["url"]}) for r in rows(form, "title", "url")] or None,
                "zoom": None if form.get("zoom") == "on" else False,
                "private": True if form.get("private") == "on" else None,
            }
            for k, v in values.items():
                if v is None:
                    spec.pop(k, None)
                else:
                    spec[k] = v
        repo.set_state("onboarding.types_reviewed", True, clock())
        return save(view, change, f"{'Added' if new else 'Edited'} incident type {key}",
                    f"Incident type {key} saved.", "/settings/types") or back(f"/settings/types/{slug}")

    @action("/settings/types/{slug}/delete", "admin")
    def delete_type(request, view, form, slug: str):
        users = used_slugs("type_slug")
        if slug in users:
            flash(view, f"{slug} is used by {users[slug]} and other incidents, so it cannot be deleted.", "error")
            return back("/settings/types")

        def change(doc):
            (doc.get("incident_types") or {}).pop(slug, None)
        return save(view, change, f"Deleted incident type {slug}", f"Deleted {slug}.", "/settings/types") \
            or back("/settings/types")

    # ---- settings: custom fields ----------------------------------------------------------------------

    @page("/settings/fields", "admin")
    def fields_page(request, view):
        return settings_page(request, view, "settings/fields.html", fields=cfg().custom_fields)

    @page("/settings/fields/{slug}", "admin")
    def field_page(request, view, slug: str):
        defs = cfg().custom_fields
        f = None if slug == "new" else cfg().custom_field(slug)
        if slug != "new" and f is None:
            raise HTTPException(404)
        earlier = [d for d in defs if d.type in CONTROLLER_TYPES and (f is None or defs.index(d) < defs.index(f))]
        return settings_page(request, view, "settings/field.html", f=f, field_types=FIELD_TYPES, forms=FORMS,
                             choice_types=CHOICE_TYPES, controllers=earlier)

    def field_from_form(form, slug: str) -> dict:
        ftype = str(form.get("type", ""))
        forms = [x for x in FORMS if form.get(f"form_{x}") == "on"]
        required = [x for x in forms if form.get(f"required_{x}") == "on"]
        raw: dict = {"slug": slug, "name": str(form.get("name", "")).strip(), "type": ftype}
        if form.get("description"):
            raw["description"] = str(form.get("description")).strip()
        if forms != ["declare", "update"]:
            raw["forms"] = flow_list(forms)
        if required:
            raw["required"] = True if required == forms else flow_list(required)
        if ftype in CHOICE_TYPES:
            raw["options"] = flow_list([x.strip() for x in str(form.get("options", "")).splitlines() if x.strip()])
        show = {}
        if form.getlist("when_types"):
            show["incident_types"] = flow_list([str(x) for x in form.getlist("when_types")])
        if form.getlist("when_severities"):
            show["severities"] = flow_list([str(x) for x in form.getlist("when_severities")])
        conditions = {}
        for r in rows(form, "when_field", "when_values"):
            ctrl = cfg().custom_field(r["when_field"])
            if not ctrl or not r["when_values"]:
                continue
            if ctrl.type == "checkbox":
                conditions[ctrl.slug] = r["when_values"].lower() in ("true", "yes", "on", "1", "ticked")
            else:
                values = [v.strip() for v in r["when_values"].split(",") if v.strip()]
                conditions[ctrl.slug] = values[0] if len(values) == 1 else flow_list(values)
        if conditions:
            show["fields"] = flow(conditions)
        if show:
            raw["show_when"] = show
        if form.get("show_on_pinned_message") != "on":
            raw["show_on_pinned_message"] = False
        return raw

    @action("/settings/fields/{slug}", "admin")
    def save_field(request, view, form, slug: str):
        from ruamel.yaml.comments import CommentedMap

        new = slug == "new"
        key = str(form.get("slug", "")).strip() if new else slug

        def change(doc):
            items = doc.get("custom_fields")
            if not isinstance(items, list):
                items = doc["custom_fields"] = []
            entry = CommentedMap(field_from_form(form, key))
            index = next((i for i, item in enumerate(items) if isinstance(item, dict) and item.get("slug") == key), None)
            if new:
                if index is not None:
                    raise ConfigError(f"There is already a field called {key}")
                items.append(entry)
            else:
                items[index] = entry
        return save(view, change, f"{'Added' if new else 'Edited'} custom field {key}", f"Field {key} saved.",
                    "/settings/fields") or field_page(request, view, slug)

    @action("/settings/fields/{slug}/move", "admin")
    def move_field(request, view, form, slug: str):
        step = -1 if form.get("direction") == "up" else 1

        def change(doc):
            items = doc.get("custom_fields") or []
            i = next(i for i, item in enumerate(items) if item.get("slug") == slug)
            j = i + step
            if 0 <= j < len(items):
                items[i], items[j] = items[j], items[i]
        return save(view, change, f"Moved custom field {slug}", "Order saved.", "/settings/fields") \
            or back("/settings/fields")

    @action("/settings/fields/{slug}/delete", "admin")
    def delete_field(request, view, form, slug: str):
        def change(doc):
            items = doc.get("custom_fields") or []
            doc["custom_fields"] = [item for item in items if item.get("slug") != slug]
        return save(view, change, f"Deleted custom field {slug}",
                    f"Deleted {slug}. Values already stored on incidents are kept.", "/settings/fields") \
            or back("/settings/fields")

    # ---- settings: workflows ------------------------------------------------------------------------

    def engine():
        return runtime.engine or WorkflowEngine(workflows=(), service=service, session=object(),
                                                submit=lambda *a, **k: None)

    @page("/settings/workflows", "admin")
    def workflows_page(request, view):
        loaded = list(runtime.engine.workflows) if runtime.engine else []
        last_runs = {}
        for run in repo.runs(limit=500):
            last_runs.setdefault(run.workflow_id, run)
        return settings_page(request, view, "settings/workflows.html", files=store.workflow_files(),
                             workflows=loaded, last_runs=last_runs, directory=store.workflows_dir())

    def parse_text(text: str):
        import yaml

        try:
            docs = [d for d in yaml.safe_load_all(text) if d is not None]
        except yaml.YAMLError as exc:
            raise WorkflowError(f"Not valid YAML: {exc}") from None
        out = []
        for doc in docs:
            for item in (doc if isinstance(doc, list) else [doc]):
                out.append(parse_workflow(item, cfg()))
        return out

    @page("/settings/workflows/{name}", "admin")
    def workflow_page(request, view, name: str, text: str | None = None, result=None, status: int = 200):
        new = name == "new"
        if text is None:
            try:
                text = NEW_WORKFLOW if new else store.workflow_text(name)
            except (FileNotFoundError, ConfigError):
                raise HTTPException(404) from None
        return render(request, view, "settings/workflow.html", status=status, section="workflows", name=name,
                      new=new, text=text, result=result, incidents=repo.list_incidents(limit=30),
                      actions=sorted(ACTIONS), triggers=list(TRIGGERS))

    @action("/settings/workflows/{name}", "admin")
    def save_workflow(request, view, form, name: str):
        text = str(form.get("text", "")).replace("\r\n", "\n")
        what = str(form.get("do", "save"))
        filename = str(form.get("filename", "")).strip().lower() if name == "new" else name
        if name == "new" and filename and not filename.endswith((".yaml", ".yml")):
            filename += ".yaml"
        if what == "check" or what == "test":
            try:
                parsed = parse_text(text)
            except WorkflowError as exc:
                return workflow_page(request, view, name, text, {"error": str(exc)}, 400)
            result = {"ok": f"Valid: {', '.join(w.id for w in parsed)}"}
            if what == "test":
                try:
                    inc = load(int(form.get("incident", 0)), view)
                except (ValueError, HTTPException):
                    return workflow_page(request, view, name, text, {"error": "Pick an incident to test with."}, 400)
                result["tests"] = [
                    {"id": w.id, "result": json.dumps(engine().dry_run(
                        w, incident_dict(inc, cfg(), repo.roles(inc.id)), w.triggers[0]), indent=2, default=str)}
                    for w in parsed]
            return workflow_page(request, view, name, text, result)
        if name == "new" and filename in store.workflow_files():
            return workflow_page(request, view, name, text, {"error": f"{filename} already exists."}, 400)
        try:
            count = store.save_workflow(filename, text, view.actor)
        except (ConfigError, WorkflowError) as exc:
            return workflow_page(request, view, name, text, {"error": str(exc)}, 400)
        flash(view, f"Saved {filename}. {count} workflow(s) are loaded and live.")
        return back(f"/settings/workflows/{filename}")

    @action("/settings/workflows/{name}/delete", "admin")
    def delete_workflow(request, view, form, name: str):
        try:
            store.delete_workflow(name, view.actor)
            flash(view, f"Deleted {name}. It can be restored from History.")
        except (ConfigError, FileNotFoundError) as exc:
            flash(view, str(exc) or "No such file.", "error")
        return back("/settings/workflows")

    @action("/settings/workflows/{name}/toggle", "admin")
    def toggle_workflow(request, view, form, name: str):
        wid, enable = str(form.get("id", "")), form.get("enabled") == "1"
        try:
            store.set_workflow_enabled(name, wid, enable, view.actor)
            flash(view, f"{wid} {'enabled' if enable else 'disabled'}.")
        except (ConfigError, WorkflowError, FileNotFoundError) as exc:
            flash(view, str(exc), "error")
        return back("/settings/workflows")

    # ---- settings: webhooks ---------------------------------------------------------------------------

    @page("/settings/webhooks", "admin")
    def webhooks(request, view):
        edit = request.query_params.get("edit")
        current = next((w for w in cfg().webhooks if w.name == edit), None)
        recent = list(reversed(repo.deliveries()[-50:]))
        return settings_page(request, view, "settings/webhooks.html", hooks=cfg().webhooks, edit=current,
                             event_types=EVENT_TYPES, deliveries=recent)

    @action("/settings/webhooks", "admin")
    def save_webhook(request, view, form):
        from ..naming import slugify

        original = str(form.get("original", ""))
        name = slugify(str(form.get("name", "")))
        events = [e for e in EVENT_TYPES if form.get(f"event_{e}") == "on"]
        entry = {"name": name, "url": str(form.get("url", "")).strip(),
                 "secret_env": str(form.get("secret_env", "")).strip()}
        if events and len(events) < len(EVENT_TYPES):
            entry["events"] = events
        if form.get("include_private") == "on":
            entry["include_private"] = True

        def change(doc):
            hooks = doc.get("webhooks")
            if not isinstance(hooks, list):
                hooks = doc["webhooks"] = []
            index = next((i for i, h in enumerate(hooks) if isinstance(h, dict) and h.get("name") == original), None)
            if index is None:
                hooks.append(entry)
            else:
                hooks[index] = entry
        return save(view, change, f"Saved webhook {name}", f"Webhook {name} saved.", "/settings/webhooks") \
            or back("/settings/webhooks" + (f"?edit={quote(original)}" if original else ""))

    @action("/settings/webhooks/{name}/delete", "admin")
    def delete_webhook(request, view, form, name: str):
        def change(doc):
            doc["webhooks"] = [h for h in (doc.get("webhooks") or []) if h.get("name") != name]
        return save(view, change, f"Deleted webhook {name}", f"Deleted {name}.", "/settings/webhooks") \
            or back("/settings/webhooks")

    # ---- settings: API keys and users --------------------------------------------------------------------

    @page("/settings/apikeys", "admin")
    def apikeys(request, view):
        return settings_page(request, view, "settings/apikeys.html", keys=repo.api_keys(),
                             api_enabled=cfg().api.enabled)

    @action("/settings/apikeys", "admin")
    def create_apikey(request, view, form):
        name = str(form.get("name", "")).strip()
        try:
            token = create_key(repo, name, can_write=form.get("write") == "on", now=clock(),
                               can_read_private=form.get("private") == "on")
        except ApiKeyError as exc:
            flash(view, str(exc), "error")
            return back("/settings/apikeys")
        shown_secrets[view.session.id] = (f"API key {name}", token)
        return back("/settings/apikeys")

    @action("/settings/apikeys/{name}/revoke", "admin")
    def revoke_apikey(request, view, form, name: str):
        if repo.revoke_api_key(name, clock()):
            flash(view, f"Revoked {name}.")
        return back("/settings/apikeys")

    @page("/settings/users", "admin")
    def users(request, view):
        return settings_page(request, view, "settings/users.html", users=repo.users(), roles=auth.ROLES,
                             role_help=auth.ROLE_HELP, sso=cfg().web.sso, password_login=cfg().web.password_login,
                             secret_set=bool(cfg().web.sso and runtime.env.get(cfg().web.sso.client_secret_env)))

    @action("/settings/sso", "admin")
    def save_sso(request, view, form):
        provider = str(form.get("provider", ""))

        def change(doc):
            if provider == "off":
                set_path(doc, "web.sso", None)
                set_path(doc, "web.password_login", None)
                return
            from ruamel.yaml.comments import CommentedMap

            sso = CommentedMap()
            sso["provider"] = provider
            if provider == "oidc" or str(form.get("issuer", "")).strip():
                sso["issuer"] = str(form.get("issuer", "")).strip()
            sso["client_id"] = str(form.get("client_id", "")).strip()
            sso["client_secret_env"] = str(form.get("client_secret_env", "")).strip() or "SSO_CLIENT_SECRET"
            if lines(form.get("allowed_domains")):
                sso["allowed_domains"] = flow_list(lines(form.get("allowed_domains")))
            sso["default_role"] = str(form.get("default_role", "viewer"))
            if lines(form.get("admins")):
                sso["admins"] = flow_list([a.lower() for a in lines(form.get("admins"))])
            set_path(doc, "web.sso", sso)
            set_path(doc, "web.password_login", None if form.get("password_login") == "on" else False)
        return save(view, change, "Single sign-on settings", "Sign-in settings saved.", "/settings/users") \
            or back("/settings/users")

    # ---- settings: alert sources -------------------------------------------------------------------

    ALERT_FIELDS = ("lead", "type", "severity", "title", "summary", "dedup_key", "declare_when", "resolve_when")

    @page("/settings/alerts", "admin")
    def alerts_page(request, view):
        edit = request.query_params.get("edit")
        base = cfg().web.public_url or str(request.base_url).rstrip("/")
        return settings_page(request, view, "settings/alerts.html", sources=cfg().alert_sources,
                             edit=cfg().alert_source(edit) if edit else None, recent=repo.alerts(limit=50),
                             base=base, api_enabled=cfg().api.enabled, fields=ALERT_FIELDS)

    @action("/settings/alerts", "admin")
    def save_alert_source(request, view, form):
        from ruamel.yaml.comments import CommentedMap

        from ..naming import slugify

        original = str(form.get("original", ""))
        name = slugify(str(form.get("name", "")))
        entry = CommentedMap(name=name)
        for key in ALERT_FIELDS:
            value = str(form.get(key, "")).strip()
            if value:
                entry[key] = value
        if form.get("auto_resolve") == "on":
            entry["auto_resolve"] = True
        if form.get("private") == "on":
            entry["private"] = True

        def change(doc):
            items = doc.get("alert_sources")
            if not isinstance(items, list):
                items = doc["alert_sources"] = []
            index = next((i for i, a in enumerate(items) if isinstance(a, dict) and a.get("name") == original), None)
            if index is None:
                items.append(entry)
            else:
                items[index] = entry
        return save(view, change, f"Saved alert source {name}", f"Alert source {name} saved.", "/settings/alerts") \
            or back("/settings/alerts" + (f"?edit={quote(original)}" if original else ""))

    @action("/settings/alerts/{name}/delete", "admin")
    def delete_alert_source(request, view, form, name: str):
        def change(doc):
            doc["alert_sources"] = [a for a in (doc.get("alert_sources") or []) if a.get("name") != name]
        return save(view, change, f"Deleted alert source {name}", f"Deleted {name}.", "/settings/alerts") \
            or back("/settings/alerts")

    # ---- settings: audit log ---------------------------------------------------------------------------

    def audit_rows(request):
        q = request.query_params
        before = q.get("before")
        return repo.audit(limit=200, before_id=int(before) if before and before.isdigit() else None,
                          actor=q.get("actor") or None, action=q.get("action") or None)

    @page("/settings/audit", "admin")
    def audit_page(request, view):
        rows = audit_rows(request)
        return settings_page(request, view, "settings/audit.html", rows=rows,
                             filters={"actor": request.query_params.get("actor", ""),
                                      "action": request.query_params.get("action", "")},
                             more=rows[-1].id if len(rows) == 200 else None, file=cfg().audit.file)

    @page("/settings/audit.csv", "admin")
    def audit_csv(request, view):
        import csv
        import io

        buf = io.StringIO()
        out = csv.writer(buf)
        out.writerow(["id", "at", "actor", "action", "target", "ip", "outcome", "detail"])
        before = None
        while True:  # everything, newest first, in pages
            rows = repo.audit(limit=1000, before_id=before)
            for r in rows:
                cells = [r.id, r.at.isoformat(), r.actor, r.action, r.target, r.ip, r.outcome,
                         json.dumps(r.detail, default=str)]
                # never let a cell start a spreadsheet formula
                out.writerow([csv_safe(c) for c in cells])
            if len(rows) < 1000:
                break
            before = rows[-1].id
        audit.record(view.who, "audit.export", ip=client_ip(request))
        return PlainTextResponse(buf.getvalue(), media_type="text/csv; charset=utf-8",
                                 headers={"Content-Disposition": 'attachment; filename="firstresponder-audit.csv"'})

    @action("/settings/users", "admin")
    def create_user(request, view, form):
        password = str(form.get("password", "")) or secrets.token_urlsafe(15)
        try:
            user = auth.create_user(repo, str(form.get("username", "")), password, str(form.get("role", "")),
                                    now=clock())
        except auth.AuthError as exc:
            flash(view, str(exc), "error")
            return back("/settings/users")
        if not form.get("password"):
            shown_secrets[view.session.id] = (f"Password for {user.username}", password)
        else:
            flash(view, f"Created {user.username}.")
        return back("/settings/users")

    def admins_left(excluding: int) -> int:
        return sum(1 for u in repo.users() if u.role == "admin" and not u.disabled and u.id != excluding)

    @action("/settings/users/{user_id:int}", "admin")
    def update_user(request, view, form, user_id: int):
        target = repo.user(user_id)
        if target is None:
            raise HTTPException(404)
        what = str(form.get("do", ""))
        if what in ("disable", "role") and target.role == "admin" and admins_left(target.id) == 0:
            if what == "disable" or str(form.get("role")) != "admin":
                flash(view, "There must always be at least one active admin.", "error")
                return back("/settings/users")
        if what == "role" and str(form.get("role")) in auth.ROLES:
            repo.update_user(user_id, role=str(form.get("role")))
            flash(view, f"{target.username} is now {form.get('role')}.")
        elif what == "disable":
            repo.update_user(user_id, disabled=True)
            repo.delete_sessions(user_id=user_id)
            flash(view, f"Disabled {target.username} and signed them out.")
        elif what == "enable":
            repo.update_user(user_id, disabled=False)
            flash(view, f"Enabled {target.username}.")
        elif what == "reset":
            password = secrets.token_urlsafe(15)
            auth.set_password(repo, target, password)
            shown_secrets[view.session.id] = (f"New password for {target.username}", password)
        return back("/settings/users")

    # ---- settings: raw YAML and history ------------------------------------------------------------------

    @page("/settings/yaml", "admin")
    def yaml_page(request, view, text: str | None = None, error: str | None = None, status: int = 200):
        return render(request, view, "settings/yaml.html", status=status, section="yaml",
                      text=store.text() if text is None else text, error=error, config_file=str(store.path))

    @action("/settings/yaml", "admin")
    def save_yaml(request, view, form):
        text = str(form.get("text", "")).replace("\r\n", "\n")
        try:
            notes = store.save_text(text, view.actor, "Edited the YAML directly")
        except ConfigError as exc:
            return yaml_page(request, view, text, str(exc), 400)
        flash(view, "Saved and applied.")
        for note in notes:
            flash(view, note, "warn")
        return back("/settings/yaml")

    @page("/settings/history", "admin")
    def history(request, view):
        return settings_page(request, view, "settings/history.html", revisions=repo.revisions(limit=200))

    @page("/settings/history/{revision_id:int}", "admin")
    def revision(request, view, revision_id: int):
        rev = repo.revision(revision_id)
        if rev is None:
            raise HTTPException(404)
        return render(request, view, "settings/revision.html", section="history", rev=rev)

    @action("/settings/history/{revision_id:int}/restore", "admin")
    def restore(request, view, form, revision_id: int):
        try:
            notes = store.restore(revision_id, view.actor)
        except (ConfigError, WorkflowError, FileNotFoundError) as exc:
            flash(view, f"Could not restore: {exc}", "error")
            return back(f"/settings/history/{revision_id}")
        flash(view, "Restored and applied.")
        for note in notes:
            flash(view, note, "warn")
        return back("/settings/history")
