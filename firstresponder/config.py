"""Load and validate firstresponder.yaml: incident types (who to invite, which
playbooks to bookmark), severities, statuses, channel naming, Zoom and
reminders. Secrets come from environment variables, never from this file."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from zoneinfo import ZoneInfo

import yaml

from .naming import slugify


class ConfigError(ValueError):
    """The config file is missing something or has a value we cannot use."""


@dataclass(frozen=True)
class Link:
    title: str
    url: str


@dataclass(frozen=True)
class Choice:
    slug: str
    name: str
    emoji: str = ""  # Slack emoji code, e.g. ":red_circle:"


@dataclass(frozen=True)
class IncidentType:
    slug: str
    name: str
    channel_slug: str
    invite_users: tuple[str, ...] = ()
    invite_groups: tuple[str, ...] = ()
    bookmarks: tuple[Link, ...] = ()
    zoom: bool = True
    private: bool = False  # incidents of this type are always private


@dataclass(frozen=True)
class ZoomSettings:
    enabled: bool = False
    topic: str = "Incident bridge {identifier}"
    user: str = "me"


@dataclass(frozen=True)
class WebhookTarget:
    """An outbound webhook. The signing secret is read from the environment
    variable named by secret_env, so it never sits in this file."""

    name: str
    url: str
    secret_env: str
    events: tuple[str, ...] = ()  # empty: every event
    include_private: bool = False  # private incidents are not sent unless this is true
    allow_private_network: bool = False  # may reach a private-network address (e.g. an internal SIEM)

    def wants(self, event_type: str) -> bool:
        return not self.events or event_type in self.events


@dataclass(frozen=True)
class Connection:
    """An approved outbound destination for workflow steps: the only way a step
    may send a secret. url is a base: requests must stay under it. secrets are
    the environment variables steps using this connection may send. Without
    allow_private_network, the address connected to must be on the public
    internet (no private, loopback, link-local or cloud metadata addresses)."""

    name: str
    url: str
    secrets: tuple[str, ...] = ()
    allow_private_network: bool = False

    def covers(self, url: str) -> bool:
        """url is this connection's base URL, or below it (not merely sharing a prefix)."""
        base = self.url.rstrip("/")
        return url == base or url.startswith(base + "/") or url.startswith(base + "?")


@dataclass(frozen=True)
class ApiSettings:
    enabled: bool = False
    host: str = "127.0.0.1"
    port: int = 8080


@dataclass(frozen=True)
class SsoSettings:
    """Single sign-on with OpenID Connect. provider "slack" is Sign in with Slack."""

    provider: str = "oidc"           # slack | oidc
    issuer: str = ""                 # https://slack.com, https://login.microsoftonline.com/<tenant>/v2.0, ...
    client_id: str = ""
    client_secret_env: str = "SSO_CLIENT_SECRET"
    scopes: tuple[str, ...] = ("openid", "email", "profile")
    allowed_domains: tuple[str, ...] = ()   # email domains allowed to sign in; empty: any verified email
    default_role: str = "viewer"            # role for people signing in for the first time
    admins: tuple[str, ...] = ()            # emails that are always admin
    label: str = "Sign in with SSO"


@dataclass(frozen=True)
class WebSettings:
    """The web UI. It is served on the API's host and port."""

    enabled: bool = False
    public_url: str | None = None  # e.g. https://firstresponder.example.com; used for links from Slack
    session_hours: int = 12
    sso: SsoSettings | None = None
    password_login: bool = True  # local accounts; keep on for break-glass access


@dataclass(frozen=True)
class RunbookStep:
    title: str
    section: str | None = None
    assignee: str | None = None         # lead | role:<slug> (resolved when the runbook is attached)
    due_in_minutes: int | None = None


@dataclass(frozen=True)
class RunbookDef:
    """A checklist for a kind of incident. Attached to an incident, its steps become
    tasks (grouped by section), so they are tracked, assigned and measured like any task."""

    id: str
    title: str
    steps: tuple[RunbookStep, ...]
    description: str = ""
    url: str | None = None              # the full runbook (wiki, Confluence, Notion): bookmarked in the channel
    incident_types: tuple[str, ...] = ()
    severities: tuple[str, ...] = ()
    auto_attach: bool = False           # attach when an incident matches (declared, or its type or severity changes)

    def applies(self, inc) -> bool:
        if self.incident_types and inc.type_slug not in self.incident_types:
            return False
        if self.severities and inc.severity_slug not in self.severities:
            return False
        return True


@dataclass(frozen=True)
class ManagedBy:
    """Where settings are changed. git: firstresponder.yaml and the workflows are
    read-only in the web console; changes go through pull requests and the pipeline."""

    source: str = "web"                 # web | git
    repository: str | None = None       # e.g. https://github.com/acme/firstresponder-config
    branch: str = "main"

    @property
    def git(self) -> bool:
        return self.source == "git"

    @property
    def message(self) -> str:
        where = f" to {self.repository} ({self.branch})" if self.repository else ""
        return (f"Managed in git: settings and workflows change through a pull request{where}, "
                "and the pipeline checks and deploys them.")


@dataclass(frozen=True)
class FormDef:
    """A custom form: a named set of custom fields collected at any point of an incident."""

    id: str
    title: str                                        # Slack shows at most 24 characters
    sections: tuple[tuple[str, tuple[str, ...]], ...]  # (section title or "", field slugs)
    description: str = ""
    required: tuple[str, ...] = ()
    incident_types: tuple[str, ...] = ()
    severities: tuple[str, ...] = ()
    available: str = "any"                            # open | resolved | any
    post_to_channel: bool = True
    submit_label: str = "Submit"

    @property
    def fields(self) -> tuple[str, ...]:
        return tuple(slug for _, slugs in self.sections for slug in slugs)

    def applies(self, inc) -> bool:
        if self.incident_types and inc.type_slug not in self.incident_types:
            return False
        if self.severities and inc.severity_slug not in self.severities:
            return False
        return {"open": inc.is_open, "resolved": not inc.is_open}.get(self.available, True)


@dataclass(frozen=True)
class FormLayout:
    """Sections and hidden built-in inputs for the declare, update and resolve forms."""

    sections: tuple[tuple[str, tuple[str, ...]], ...] = ()
    hide: tuple[str, ...] = ()


HIDEABLE = {"declare": ("summary", "current_status", "next_steps"), "update": ("current_status", "next_steps"),
            "resolve": ()}


@dataclass(frozen=True)
class RetroQuestion:
    slug: str
    prompt: str


DEFAULT_RETRO_QUESTIONS = (
    RetroQuestion("went_well", "What went well?"),
    RetroQuestion("could_improve", "What could have gone better?"),
    RetroQuestion("lucky", "Where did we get lucky?"),
    RetroQuestion("changes", "What should we change? One idea per line."),
)


@dataclass(frozen=True)
class RetroSettings:
    """Retrospectives run in the incident channel after it is resolved."""

    ask_on_resolve: bool = True               # post "Run a retrospective?" when an incident is resolved
    required_for: tuple[str, ...] = ()        # severities that start one automatically, no question asked
    questions: tuple[RetroQuestion, ...] = DEFAULT_RETRO_QUESTIONS
    collect_hours: int = 48                   # input closes (and is summarized) after this long
    remind_after_hours: int = 24              # nudge people who have not answered yet


@dataclass(frozen=True)
class AiSettings:
    """Optional AI assistance. Off unless provider is set. The model only drafts:
    people review everything before it is posted as final or turned into tasks."""

    provider: str = "none"                    # none | anthropic | bedrock
    model: str = "claude-opus-5-5"
    api_key_env: str = "ANTHROPIC_API_KEY"    # anthropic provider
    aws_region: str | None = None             # bedrock provider (uses the AWS credentials of the host)
    send_private_incidents: bool = False
    features: tuple[str, ...] = ("catch_up", "retro_summary")

    @property
    def enabled(self) -> bool:
        return self.provider != "none"

    def has(self, feature: str) -> bool:
        return self.enabled and feature in self.features


AI_FEATURES = ("catch_up", "retro_summary")


@dataclass(frozen=True)
class AuditSettings:
    file: str | None = None        # also append JSON lines here (relative to this config file), for a SIEM
    log_views: bool = True         # record who opened which incident


@dataclass(frozen=True)
class AlertSource:
    """Alerts POSTed to /api/v1/alerts/<name> become incidents. Every text
    value is a template over the alert (the JSON body, as `alert`)."""

    name: str
    lead: str                       # Slack user ID (or a template giving one)
    type: str                       # incident type slug (or template)
    severity: str                   # severity slug (or template)
    title: str = "{{ alert.title or alert.name or 'Alert' }}"
    summary: str = ""
    dedup_key: str = ""             # same key while an incident is open: add to it instead of declaring again
    declare_when: str = ""          # template; empty means always. Falsy (false, no, 0, empty): ignore the alert
    resolve_when: str = ""          # template; truthy: the source says it is resolved
    auto_resolve: bool = False      # resolve the incident when resolve_when holds (else just note it)
    private: bool = False


DEFAULT_SEVERITIES = (
    Choice("sev1", "SEV1 - Critical", ":red_circle:"),
    Choice("sev2", "SEV2 - High", ":large_orange_circle:"),
    Choice("sev3", "SEV3 - Medium", ":large_yellow_circle:"),
    Choice("sev4", "SEV4 - Low", ":large_blue_circle:"),
)
# Severities without an emoji get one by position (most severe first).
SEVERITY_EMOJI = (":red_circle:", ":large_orange_circle:", ":large_yellow_circle:", ":large_blue_circle:",
                  ":white_circle:")
DEFAULT_STATUSES = (
    Choice("investigating", "Investigating", ":mag:"),
    Choice("identified", "Identified", ":dart:"),
    Choice("contained", "Contained", ":shield:"),
    Choice("monitoring", "Monitoring", ":eyes:"),
)
STATUS_EMOJI = {"investigating": ":mag:", "identified": ":dart:", "contained": ":shield:",
                "mitigated": ":shield:", "monitoring": ":eyes:", "resolved": ":white_check_mark:"}
RESOLVED = Choice("resolved", "Resolved", ":white_check_mark:")
# The Incident Lead is built in (every incident has one); these are the extra roles.
DEFAULT_ROLES = (
    Choice("comms", "Communications Lead"),
    Choice("tech", "Technical Lead"),
    Choice("scribe", "Scribe"),
)
DEFAULT_TYPES = (IncidentType("security", "Security", "security"),)


@dataclass(frozen=True)
class Config:
    slash_command: str = "/ir"
    identifier_prefix: str = "IR"
    channel_prefix: str = "ir"
    channel_date_format: str = "%Y-%m-%d"
    private_channels: bool = True
    set_channel_topic: bool = True
    timezone: str = "UTC"
    announce_channel: str | None = None
    severities: tuple[Choice, ...] = DEFAULT_SEVERITIES
    statuses: tuple[Choice, ...] = DEFAULT_STATUSES
    roles: tuple[Choice, ...] = DEFAULT_ROLES
    incident_types: tuple[IncidentType, ...] = DEFAULT_TYPES
    default_incident_type: str | None = None
    default_next_update_minutes: int = 60
    reminder_minutes_before: int = 0
    pin_kickoff_message: bool = True
    zoom: ZoomSettings = field(default_factory=ZoomSettings)
    default_bookmarks: tuple[Link, ...] = ()
    webhooks: tuple[WebhookTarget, ...] = ()
    connections: tuple[Connection, ...] = ()
    api: ApiSettings = field(default_factory=ApiSettings)
    web: WebSettings = field(default_factory=WebSettings)
    audit: AuditSettings = field(default_factory=AuditSettings)
    retrospectives: RetroSettings = field(default_factory=RetroSettings)
    ai: AiSettings = field(default_factory=AiSettings)
    managed_by: ManagedBy = field(default_factory=ManagedBy)
    runbooks: tuple[RunbookDef, ...] = ()
    forms: tuple[FormDef, ...] = ()
    form_layout: dict = field(default_factory=dict)   # "declare" | "update" | "resolve" -> FormLayout

    def connection(self, name: str) -> "Connection | None":
        return next((c for c in self.connections if c.name == name), None)

    def own_secrets(self) -> frozenset[str]:
        """Environment variables that hold FirstResponder's own secrets. No
        workflow step and no connection may send them anywhere."""
        names = {"SLACK_BOT_TOKEN", "SLACK_APP_TOKEN", "SLACK_SIGNING_SECRET", "DATABASE_URL", "POSTGRES_PASSWORD",
                 "ZOOM_ACCOUNT_ID", "ZOOM_CLIENT_ID", "ZOOM_CLIENT_SECRET", self.ai.api_key_env}
        names |= {w.secret_env for w in self.webhooks}
        if self.web.sso:
            names.add(self.web.sso.client_secret_env)
        return frozenset(n for n in names if n)

    def runbook(self, runbook_id: str) -> "RunbookDef | None":
        return next((r for r in self.runbooks if r.id == runbook_id), None)

    def form(self, form_id: str) -> "FormDef | None":
        return next((f for f in self.forms if f.id == form_id), None)

    def layout(self, form: str) -> FormLayout:
        return self.form_layout.get(form) or FormLayout()
    alert_sources: tuple[AlertSource, ...] = ()
    update_overdue_minutes: int = 5  # incident.update_overdue fires this long after a missed update
    custom_fields: tuple = ()  # tuple[fields.FieldDef, ...]
    workflows_dir: str = "workflows"  # relative to this config file

    def custom_field(self, slug: str):
        return next((f for f in self.custom_fields if f.slug == slug), None)

    @property
    def has_conditional_fields(self) -> bool:
        return any(f.conditional for f in self.custom_fields)

    def webhook_routes(self, event_type: str, private: bool = False) -> list[str]:
        return [w.name for w in self.webhooks if w.wants(event_type) and (w.include_private or not private)]

    def alert_source(self, name: str) -> AlertSource | None:
        return next((a for a in self.alert_sources if a.name == name), None)

    @property
    def tz(self) -> ZoneInfo:
        return ZoneInfo(self.timezone)

    def incident_type(self, slug: str | None) -> IncidentType | None:
        return next((t for t in self.incident_types if t.slug == slug), None)

    def severity(self, slug: str | None) -> Choice | None:
        return next((s for s in self.severities if s.slug == slug), None)

    def status(self, slug: str | None) -> Choice | None:
        if slug == RESOLVED.slug:
            return RESOLVED
        return next((s for s in self.statuses if s.slug == slug), None)

    def severity_emoji(self, slug: str | None) -> str:
        for i, sev in enumerate(self.severities):
            if sev.slug == slug:
                return sev.emoji or SEVERITY_EMOJI[min(i, len(SEVERITY_EMOJI) - 1)]
        return ":grey_question:"

    def status_emoji(self, slug: str | None) -> str:
        found = self.status(slug)
        return (found.emoji if found else "") or STATUS_EMOJI.get(slug or "", ":small_blue_diamond:")


_TOP_KEYS = {
    "slash_command", "identifier_prefix", "channel", "announce_channel", "severities", "statuses", "roles",
    "incident_types", "default_incident_type", "default_next_update_minutes", "reminder_minutes_before",
    "pin_kickoff_message", "zoom", "default_bookmarks", "webhooks", "api", "web", "custom_fields", "workflows_dir",
    "audit", "alert_sources", "update_overdue_minutes", "retrospectives", "ai", "forms", "form_layout",
    "managed_by", "runbooks", "connections",
}
_FIELD_KEYS = {"slug", "name", "type", "forms", "required", "options", "description", "show_when",
               "show_on_pinned_message"}
_FIELD_SLUG = re.compile(r"^[a-z][a-z0-9_]{0,39}$")
MAX_CUSTOM_FIELDS = 30


def _field_conditions(raw, where: str, earlier: dict, forms: tuple) -> tuple:
    """show_when.fields: {controller_slug: value or [values]}. A controller must be
    a select, multi_select or checkbox defined above this field, so conditions
    can never loop. A field on the declare form can only depend on fields that
    are also on the declare form (nothing else has a value yet)."""
    from .fields import CONTROLLER_TYPES

    out = []
    for slug, accepted in _mapping(raw, f"{where}.show_when.fields").items():
        ctrl = earlier.get(slug)
        if ctrl is None:
            raise ConfigError(f"{where}.show_when.fields.{slug}: must name a custom field defined above this one")
        if ctrl.type not in CONTROLLER_TYPES:
            raise ConfigError(f"{where}.show_when.fields.{slug}: only select, multi_select and checkbox fields "
                              "can control other fields")
        if "declare" in forms and "declare" not in ctrl.forms:
            raise ConfigError(f"{where}.show_when.fields.{slug}: this field is on the declare form, so {slug} "
                              "must be on the declare form too")
        values = tuple(accepted if isinstance(accepted, list) else [accepted])
        if not values:
            raise ConfigError(f"{where}.show_when.fields.{slug}: list at least one value")
        if ctrl.type == "checkbox":
            if any(not isinstance(v, bool) for v in values):
                raise ConfigError(f"{where}.show_when.fields.{slug}: use true or false for a checkbox")
        else:
            values = tuple(str(v) for v in values)
            unknown = [v for v in values if v not in ctrl.options]
            if unknown:
                raise ConfigError(f"{where}.show_when.fields.{slug}: {unknown} are not options of {slug}")
        out.append((slug, values))
    return tuple(out)


def _custom_fields(raw, types, severities) -> tuple:
    from .fields import CHOICE_TYPES, FIELD_TYPES, FORMS, FieldDef

    type_slugs, severity_slugs = {t.slug for t in types}, {s.slug for s in severities}
    out = []
    for i, item in enumerate(_list(raw, "custom_fields")):
        where = f"custom_fields[{i}]"
        item = _mapping(item, where)
        unknown = set(item) - _FIELD_KEYS
        if unknown:
            raise ConfigError(f"{where}: unknown keys {sorted(unknown)}")
        slug = str(item.get("slug") or "")
        if not _FIELD_SLUG.match(slug):
            raise ConfigError(f"{where}.slug must be lowercase letters, numbers and _ (start with a letter), "
                              "e.g. affected_systems")
        where = f"custom_fields.{slug}"
        name = str(item.get("name") or "").strip()
        if not name or len(name) > 60:
            raise ConfigError(f"{where} needs a name of 1-60 characters")
        ftype = item.get("type")
        if ftype not in FIELD_TYPES:
            raise ConfigError(f"{where}.type must be one of {list(FIELD_TYPES)}")

        forms = tuple(_list(item.get("forms", ["declare", "update"]), f"{where}.forms"))
        if not forms or any(f not in FORMS for f in forms) or len(set(forms)) != len(forms):
            raise ConfigError(f"{where}.forms must list one or more of {list(FORMS)}")
        required = item.get("required", False)
        if isinstance(required, bool):
            required_on = forms if required else ()
        else:
            required_on = tuple(_list(required, f"{where}.required"))
            if any(f not in forms for f in required_on):
                raise ConfigError(f"{where}.required can only name forms the field is on: {list(forms)}")
        if required_on and ftype == "checkbox":
            raise ConfigError(f"{where}: a checkbox cannot be required (unticked is a valid answer)")

        options = tuple(str(o).strip() for o in _list(item.get("options"), f"{where}.options"))
        if ftype in CHOICE_TYPES:
            if not 1 <= len(options) <= 100 or any(not o or len(o) > 75 for o in options):
                raise ConfigError(f"{where}.options needs 1-100 options of 1-75 characters")
            if len(set(options)) != len(options):
                raise ConfigError(f"{where}.options has duplicates")
        elif options:
            raise ConfigError(f"{where}: only select and multi_select fields take options")

        show_when = _mapping(item.get("show_when"), f"{where}.show_when")
        if set(show_when) - {"incident_types", "severities", "fields"}:
            raise ConfigError(f"{where}.show_when can only use incident_types, severities and fields")
        when_fields = _field_conditions(show_when.get("fields"), where, {f.slug: f for f in out}, forms)
        when_types = tuple(slugify(str(t)) for t in _list(show_when.get("incident_types"), f"{where}.show_when"))
        when_sevs = tuple(slugify(str(s)) for s in _list(show_when.get("severities"), f"{where}.show_when"))
        if set(when_types) - type_slugs:
            raise ConfigError(f"{where}.show_when.incident_types: unknown {sorted(set(when_types) - type_slugs)}")
        if set(when_sevs) - severity_slugs:
            raise ConfigError(f"{where}.show_when.severities: unknown {sorted(set(when_sevs) - severity_slugs)}")

        out.append(FieldDef(
            slug=slug, name=name, type=ftype, forms=forms, required_on=required_on, options=options,
            description=str(item.get("description") or "").strip(), incident_types=when_types,
            severities=when_sevs, when_fields=when_fields,
            show_on_pinned_message=bool(item.get("show_on_pinned_message", True)),
        ))
    if len({f.slug for f in out}) != len(out):
        raise ConfigError("custom_fields has two fields with the same slug")
    if len(out) > MAX_CUSTOM_FIELDS:
        raise ConfigError(f"custom_fields can have at most {MAX_CUSTOM_FIELDS} fields")
    return tuple(out)
_ENV_NAME = re.compile(r"^[A-Z_][A-Z0-9_]*$")
_LOCAL_HTTP = re.compile(r"^http://(localhost|127\.0\.0\.1)(:\d+)?(/|$)")


def _webhooks(raw) -> tuple[WebhookTarget, ...]:
    from .events import EVENT_TYPES

    out = []
    for i, item in enumerate(_list(raw, "webhooks")):
        where = f"webhooks[{i}]"
        item = _mapping(item, where)
        unknown = set(item) - {"name", "url", "secret_env", "events", "include_private", "allow_private_network"}
        if unknown:
            raise ConfigError(f"{where}: unknown keys {sorted(unknown)}")
        name = slugify(str(item.get("name") or ""))
        url = str(item.get("url") or "").strip()
        secret_env = str(item.get("secret_env") or "")
        private_net = item.get("allow_private_network", False)
        if not isinstance(private_net, bool):
            raise ConfigError(f"{where}.allow_private_network must be true or false")
        if not name:
            raise ConfigError(f"{where} needs a name")
        if not url.startswith("https://") and not (private_net and url.startswith("http://")):
            raise ConfigError(f"{where}.url must use https:// (plain http only with allow_private_network: true, "
                              "for a service on your own network)")
        if not _ENV_NAME.match(secret_env):
            raise ConfigError(f"{where}.secret_env must name an environment variable, e.g. WEBHOOK_SIEM_SECRET")
        events = tuple(str(e) for e in _list(item.get("events"), f"{where}.events"))
        bad = [e for e in events if e not in EVENT_TYPES]
        if bad:
            raise ConfigError(f"{where}.events: unknown event types {bad}; known: {list(EVENT_TYPES)}")
        out.append(WebhookTarget(name, url, secret_env, events, bool(item.get("include_private", False)), private_net))
    if len({w.name for w in out}) != len(out):
        raise ConfigError("webhooks have two entries with the same name")
    return tuple(out)


_CONNECTION_NAME = re.compile(r"^[a-z0-9][a-z0-9-]{0,39}$")


def _connections(raw) -> tuple[Connection, ...]:
    from urllib.parse import urlsplit

    out = []
    for i, item in enumerate(_list(raw, "connections")):
        where = f"connections[{i}]"
        item = _mapping(item, where)
        unknown = set(item) - {"name", "url", "secrets", "allow_private_network"}
        if unknown:
            raise ConfigError(f"{where}: unknown keys {sorted(unknown)}")
        name = str(item.get("name") or "")
        if not _CONNECTION_NAME.match(name):
            raise ConfigError(f"{where}.name must be 1-40 lowercase letters, numbers or hyphens")
        where = f"connections.{name}"
        private_net = item.get("allow_private_network", False)
        if not isinstance(private_net, bool):
            raise ConfigError(f"{where}.allow_private_network must be true or false")
        url = str(item.get("url") or "").strip().rstrip("/")
        parts = urlsplit(url)
        if parts.scheme not in ("https", "http") or not parts.hostname or parts.username or parts.password \
                or parts.query or parts.fragment or "{" in url:
            raise ConfigError(f"{where}.url must be a plain base URL such as https://siem.example.com/api "
                              "(no credentials, query or templates)")
        if parts.scheme == "http" and not private_net:
            raise ConfigError(f"{where}.url must use https:// (plain http only with allow_private_network: true)")
        names = tuple(str(n) for n in _list(item.get("secrets"), f"{where}.secrets"))
        bad = [n for n in names if not _ENV_NAME.match(n)]
        if bad:
            raise ConfigError(f"{where}.secrets must be environment variable names; not {bad}")
        out.append(Connection(name, url, names, private_net))
    if len({c.name for c in out}) != len(out):
        raise ConfigError("connections: two connections have the same name")
    return tuple(out)


_SSO_KEYS = {"provider", "issuer", "client_id", "client_secret_env", "scopes", "allowed_domains", "default_role",
             "admins", "label"}


def _sso(raw, public_url: str | None) -> SsoSettings | None:
    if raw is None:
        return None
    raw = _mapping(raw, "web.sso")
    unknown = set(raw) - _SSO_KEYS
    if unknown:
        raise ConfigError(f"web.sso: unknown keys {sorted(unknown)}")
    provider = str(raw.get("provider", "oidc"))
    if provider not in ("slack", "oidc"):
        raise ConfigError("web.sso.provider must be slack or oidc")
    issuer = str(raw.get("issuer") or ("https://slack.com" if provider == "slack" else "")).rstrip("/")
    if not issuer.startswith("https://"):
        raise ConfigError("web.sso.issuer must be an https:// URL (your identity provider)")
    client_id = str(raw.get("client_id") or "").strip()
    if not client_id:
        raise ConfigError("web.sso.client_id is required")
    secret_env = str(raw.get("client_secret_env") or "SSO_CLIENT_SECRET")
    if not _ENV_NAME.match(secret_env):
        raise ConfigError("web.sso.client_secret_env must name an environment variable")
    if not public_url:
        raise ConfigError("web.sso needs web.public_url (the sign-in callback is <public_url>/auth/callback)")
    role = str(raw.get("default_role", "viewer"))
    if role not in ("viewer", "responder", "admin"):
        raise ConfigError("web.sso.default_role must be viewer, responder or admin")
    scopes = tuple(str(s) for s in _list(raw.get("scopes"), "web.sso.scopes")) or ("openid", "email", "profile")
    if "openid" not in scopes:
        raise ConfigError("web.sso.scopes must include openid")
    return SsoSettings(
        provider=provider, issuer=issuer, client_id=client_id, client_secret_env=secret_env, scopes=scopes,
        allowed_domains=tuple(str(d).lower().lstrip("@") for d in _list(raw.get("allowed_domains"), "web.sso")),
        default_role=role, admins=tuple(str(e).lower() for e in _list(raw.get("admins"), "web.sso.admins")),
        label=str(raw.get("label") or ("Sign in with Slack" if provider == "slack" else "Sign in with SSO")),
    )


def _web(raw) -> WebSettings:
    raw = _mapping(raw, "web")
    unknown = set(raw) - {"enabled", "public_url", "session_hours", "sso", "password_login"}
    if unknown:
        raise ConfigError(f"web: unknown keys {sorted(unknown)}")
    url = str(raw.get("public_url") or "").strip().rstrip("/") or None
    if url and not (url.startswith("https://") or _LOCAL_HTTP.match(url + "/")):
        raise ConfigError("web.public_url must use https:// (plain http is only allowed for localhost)")
    sso = _sso(raw.get("sso"), url)
    password_login = bool(raw.get("password_login", True))
    if not password_login and sso is None:
        raise ConfigError("web.password_login can only be turned off when web.sso is set up")
    return WebSettings(
        enabled=bool(raw.get("enabled", False)),
        public_url=url,
        session_hours=_int(raw.get("session_hours"), "web.session_hours", 12, 1),
        sso=sso,
        password_login=password_login,
    )


_RUNBOOK_STEP_KEYS = {"title", "assignee", "due_in_minutes"}


def _runbook_step(raw, where: str, section: str | None, roles: set[str]) -> RunbookStep:
    if isinstance(raw, str):
        raw = {"title": raw}
    raw = _mapping(raw, where)
    if set(raw) - _RUNBOOK_STEP_KEYS:
        raise ConfigError(f"{where}: unknown keys {sorted(set(raw) - _RUNBOOK_STEP_KEYS)}")
    title = " ".join(str(raw.get("title") or "").split())
    if not 1 <= len(title) <= 300:
        raise ConfigError(f"{where}.title must be 1-300 characters")
    assignee = str(raw.get("assignee") or "").strip() or None
    if assignee and assignee != "lead":
        if not assignee.startswith("role:") or assignee[5:] not in roles:
            raise ConfigError(f"{where}.assignee must be lead or role:<slug> with a role defined under roles "
                              f"(known: {sorted(roles)})")
    due = raw.get("due_in_minutes")
    if due is not None and (isinstance(due, bool) or not isinstance(due, int) or not 1 <= due <= 60 * 24 * 90):
        raise ConfigError(f"{where}.due_in_minutes must be a whole number of minutes from 1 to 129600 (90 days)")
    return RunbookStep(title=title, section=section, assignee=assignee, due_in_minutes=due)


def _runbooks(raw, types, severities, roles) -> tuple[RunbookDef, ...]:
    role_slugs = {r.slug for r in roles}
    out = []
    for i, item in enumerate(_list(raw, "runbooks")):
        item = _mapping(item, f"runbooks[{i}]")
        unknown = set(item) - {"id", "title", "description", "url", "when", "auto_attach", "steps", "sections"}
        if unknown:
            raise ConfigError(f"runbooks[{i}]: unknown keys {sorted(unknown)}")
        rb_id = str(item.get("id") or "")
        if not _FORM_ID.match(rb_id):
            raise ConfigError(f"runbooks[{i}].id must be lowercase letters, numbers and hyphens, e.g. phishing-response")
        where = f"runbooks.{rb_id}"
        title = " ".join(str(item.get("title") or "").split())
        if not 1 <= len(title) <= 80:
            raise ConfigError(f"{where}.title must be 1-80 characters")
        url = str(item.get("url") or "").strip() or None
        if url and not url.startswith("https://"):
            raise ConfigError(f"{where}.url must be an https:// link")
        if ("steps" in item) == ("sections" in item):
            raise ConfigError(f"{where}: give either steps or sections (each with a title and steps)")
        steps: list[RunbookStep] = []
        if "steps" in item:
            for j, s in enumerate(_list(item["steps"], f"{where}.steps")):
                steps.append(_runbook_step(s, f"{where}.steps[{j}]", None, role_slugs))
        else:
            for k, sec in enumerate(_list(item["sections"], f"{where}.sections")):
                sec = _mapping(sec, f"{where}.sections[{k}]")
                if set(sec) - {"title", "steps"}:
                    raise ConfigError(f"{where}.sections[{k}] takes title and steps")
                name = " ".join(str(sec.get("title") or "").split())
                if not 1 <= len(name) <= 60:
                    raise ConfigError(f"{where}.sections[{k}].title must be 1-60 characters")
                for j, s in enumerate(_list(sec.get("steps"), f"{where}.sections[{k}].steps")):
                    steps.append(_runbook_step(s, f"{where}.sections[{k}].steps[{j}]", name, role_slugs))
        if not 1 <= len(steps) <= 50:
            raise ConfigError(f"{where} needs 1 to 50 steps")
        when = _mapping(item.get("when"), f"{where}.when")
        if set(when) - {"incident_types", "severities"}:
            raise ConfigError(f"{where}.when takes incident_types and severities")
        when_types = tuple(slugify(str(t)) for t in _list(when.get("incident_types"), f"{where}.when"))
        when_sevs = tuple(slugify(str(s)) for s in _list(when.get("severities"), f"{where}.when"))
        if set(when_types) - {t.slug for t in types}:
            raise ConfigError(f"{where}.when.incident_types: unknown {sorted(set(when_types) - {t.slug for t in types})}")
        if set(when_sevs) - {s.slug for s in severities}:
            raise ConfigError(f"{where}.when.severities: unknown {sorted(set(when_sevs) - {s.slug for s in severities})}")
        auto = item.get("auto_attach", False)
        if not isinstance(auto, bool):
            raise ConfigError(f"{where}.auto_attach must be true or false")
        if auto and not (when_types or when_sevs):
            raise ConfigError(f"{where}: auto_attach needs when: (incident_types and/or severities), "
                              "or it would be attached to every incident")
        out.append(RunbookDef(id=rb_id, title=title, steps=tuple(steps),
                              description=str(item.get("description") or "").strip()[:2000], url=url,
                              incident_types=when_types, severities=when_sevs, auto_attach=auto))
    if len({r.id for r in out}) != len(out):
        raise ConfigError("runbooks has two runbooks with the same id")
    return tuple(out)


def _managed_by(raw) -> ManagedBy:
    raw = _mapping(raw, "managed_by")
    if set(raw) - {"source", "repository", "branch"}:
        raise ConfigError(f"managed_by: unknown keys {sorted(set(raw) - {'source', 'repository', 'branch'})}")
    source = str(raw.get("source", "web"))
    if source not in ("web", "git"):
        raise ConfigError("managed_by.source must be web or git")
    repo = str(raw.get("repository") or "").strip() or None
    if repo and not repo.startswith("https://"):
        raise ConfigError("managed_by.repository must be an https:// link to the config repository")
    branch = str(raw.get("branch") or "main").strip()
    return ManagedBy(source=source, repository=repo, branch=branch)


_FORM_ID = re.compile(r"^[a-z][a-z0-9-]{0,39}$")


def _sections(raw, where: str, known: dict) -> tuple:
    """`fields: [a, b]` or `sections: [{title, fields}]` -> ((title, (slugs...)), ...)."""
    if "sections" in raw and "fields" in raw:
        raise ConfigError(f"{where}: use fields or sections, not both")
    if "sections" in raw:
        items = []
        for i, s in enumerate(_list(raw["sections"], f"{where}.sections")):
            s = _mapping(s, f"{where}.sections[{i}]")
            if set(s) - {"title", "fields"}:
                raise ConfigError(f"{where}.sections[{i}] takes title and fields")
            items.append((str(s.get("title") or "").strip()[:150],
                          tuple(str(x) for x in _list(s.get("fields"), f"{where}.sections[{i}].fields"))))
    else:
        items = [("", tuple(str(x) for x in _list(raw.get("fields"), f"{where}.fields")))]
    seen: set[str] = set()
    for _, slugs in items:
        for slug in slugs:
            if slug not in known:
                raise ConfigError(f"{where}: there is no custom field {slug!r}")
            if slug in seen:
                raise ConfigError(f"{where}: {slug} is listed twice")
            seen.add(slug)
    return tuple(items)


def _forms(raw, custom_fields, types, severities) -> tuple[FormDef, ...]:
    known = {f.slug: f for f in custom_fields}
    out = []
    for i, item in enumerate(_list(raw, "forms")):
        item = _mapping(item, f"forms[{i}]")
        unknown = set(item) - {"id", "title", "description", "fields", "sections", "required", "show_when",
                               "available", "post_to_channel", "submit_label"}
        if unknown:
            raise ConfigError(f"forms[{i}]: unknown keys {sorted(unknown)}")
        form_id = str(item.get("id") or "")
        if not _FORM_ID.match(form_id):
            raise ConfigError(f"forms[{i}].id must be lowercase letters, numbers and hyphens, e.g. breach-assessment")
        where = f"forms.{form_id}"
        title = str(item.get("title") or "").strip()
        if not 1 <= len(title) <= 24:
            raise ConfigError(f"{where}.title must be 1-24 characters (Slack's limit for form titles)")
        sections = _sections(item, where, known)
        slugs = [s for _, group in sections for s in group]
        if not 1 <= len(slugs) <= 30:
            raise ConfigError(f"{where} needs 1 to 30 fields")
        required = tuple(str(x) for x in _list(item.get("required"), f"{where}.required"))
        bad = [r for r in required if r not in slugs]
        if bad:
            raise ConfigError(f"{where}.required: {bad} are not fields of this form")
        if any(known[r].type == "checkbox" for r in required):
            raise ConfigError(f"{where}.required: a checkbox cannot be required (unticked is a valid answer)")
        show = _mapping(item.get("show_when"), f"{where}.show_when")
        if set(show) - {"incident_types", "severities"}:
            raise ConfigError(f"{where}.show_when takes incident_types and severities")
        when_types = tuple(slugify(str(t)) for t in _list(show.get("incident_types"), f"{where}.show_when"))
        when_sevs = tuple(slugify(str(s)) for s in _list(show.get("severities"), f"{where}.show_when"))
        if set(when_types) - {t.slug for t in types}:
            raise ConfigError(f"{where}.show_when.incident_types: unknown {sorted(set(when_types) - {t.slug for t in types})}")
        if set(when_sevs) - {s.slug for s in severities}:
            raise ConfigError(f"{where}.show_when.severities: unknown {sorted(set(when_sevs) - {s.slug for s in severities})}")
        available = str(item.get("available", "any"))
        if available not in ("open", "resolved", "any"):
            raise ConfigError(f"{where}.available must be open, resolved or any")
        submit = str(item.get("submit_label") or "Submit").strip()[:24]
        out.append(FormDef(id=form_id, title=title, sections=sections,
                           description=str(item.get("description") or "").strip()[:2000], required=required,
                           incident_types=when_types, severities=when_sevs, available=available,
                           post_to_channel=bool(item.get("post_to_channel", True)), submit_label=submit))
    if len({f.id for f in out}) != len(out):
        raise ConfigError("forms has two forms with the same id")
    return tuple(out)


def _form_layout(raw, custom_fields) -> dict:
    raw = _mapping(raw, "form_layout")
    out = {}
    for form, spec in raw.items():
        if form not in HIDEABLE:
            raise ConfigError(f"form_layout.{form}: only declare, update and resolve can be laid out here "
                              "(custom forms take sections themselves)")
        spec = _mapping(spec, f"form_layout.{form}")
        if set(spec) - {"sections", "hide"}:
            raise ConfigError(f"form_layout.{form} takes sections and hide")
        on_form = {f.slug: f for f in custom_fields if form in f.forms}
        sections = _sections({"sections": spec.get("sections") or []}, f"form_layout.{form}", on_form) \
            if spec.get("sections") else ()
        hide = tuple(str(h) for h in _list(spec.get("hide"), f"form_layout.{form}.hide"))
        bad = [h for h in hide if h not in HIDEABLE[form]]
        if bad:
            raise ConfigError(f"form_layout.{form}.hide: {bad} cannot be hidden; "
                              f"choose from {list(HIDEABLE[form]) or 'nothing'}")
        out[form] = FormLayout(sections=sections, hide=hide)
    return out


def _retros(raw, severities) -> RetroSettings:
    raw = _mapping(raw, "retrospectives")
    unknown = set(raw) - {"ask_on_resolve", "required_for", "questions", "collect_hours", "remind_after_hours"}
    if unknown:
        raise ConfigError(f"retrospectives: unknown keys {sorted(unknown)}")
    required = tuple(slugify(str(s)) for s in _list(raw.get("required_for"), "retrospectives.required_for"))
    bad = set(required) - {s.slug for s in severities}
    if bad:
        raise ConfigError(f"retrospectives.required_for: unknown severities {sorted(bad)}")
    questions = DEFAULT_RETRO_QUESTIONS
    if raw.get("questions") is not None:
        out = []
        for i, item in enumerate(_list(raw.get("questions"), "retrospectives.questions")):
            if isinstance(item, str):
                item = {"prompt": item}
            item = _mapping(item, f"retrospectives.questions[{i}]")
            prompt = str(item.get("prompt") or "").strip()
            if not prompt or len(prompt) > 150:
                raise ConfigError(f"retrospectives.questions[{i}] needs a prompt of 1-150 characters")
            slug = re.sub(r"[^a-z0-9]+", "_", str(item.get("slug") or prompt).lower()).strip("_")[:40] or f"q{i + 1}"
            out.append(RetroQuestion(slug, prompt))
        if not 1 <= len(out) <= 8:
            raise ConfigError("retrospectives.questions needs 1 to 8 questions")
        if len({q.slug for q in out}) != len(out):
            raise ConfigError("retrospectives.questions has two questions with the same slug")
        questions = tuple(out)
    collect = _int(raw.get("collect_hours"), "retrospectives.collect_hours", 48, 1)
    remind = _int(raw.get("remind_after_hours"), "retrospectives.remind_after_hours", 24, 1)
    return RetroSettings(ask_on_resolve=bool(raw.get("ask_on_resolve", True)), required_for=required,
                         questions=questions, collect_hours=collect, remind_after_hours=min(remind, collect))


def _ai(raw) -> AiSettings:
    raw = _mapping(raw, "ai")
    unknown = set(raw) - {"provider", "model", "api_key_env", "aws_region", "send_private_incidents", "features"}
    if unknown:
        raise ConfigError(f"ai: unknown keys {sorted(unknown)}")
    provider = str(raw.get("provider") or "none")
    if provider not in ("none", "anthropic", "bedrock"):
        raise ConfigError("ai.provider must be none, anthropic or bedrock")
    model = str(raw.get("model") or "claude-opus-5-5").strip()
    if not re.fullmatch(r"[a-z0-9][a-z0-9.:_-]{2,80}", model):
        raise ConfigError("ai.model must be a model ID such as claude-opus-5-5")
    key_env = str(raw.get("api_key_env") or "ANTHROPIC_API_KEY")
    if not _ENV_NAME.match(key_env):
        raise ConfigError("ai.api_key_env must name an environment variable")
    region = str(raw.get("aws_region") or "").strip() or None
    if provider == "bedrock" and not region:
        raise ConfigError("ai.aws_region is required for the bedrock provider, e.g. us-east-1")
    features = tuple(str(f) for f in _list(raw.get("features"), "ai.features")) if raw.get("features") is not None \
        else ("catch_up", "retro_summary")
    bad = [f for f in features if f not in AI_FEATURES]
    if bad:
        raise ConfigError(f"ai.features: unknown {bad}; available: {list(AI_FEATURES)}")
    return AiSettings(provider=provider, model=model, api_key_env=key_env, aws_region=region,
                      send_private_incidents=bool(raw.get("send_private_incidents", False)), features=features)


def _audit(raw) -> AuditSettings:
    raw = _mapping(raw, "audit")
    unknown = set(raw) - {"file", "log_views"}
    if unknown:
        raise ConfigError(f"audit: unknown keys {sorted(unknown)}")
    file = str(raw.get("file") or "").strip() or None
    if file and (file.startswith(("/", "\\")) or ":" in file or ".." in file.replace("\\", "/").split("/")
                 or not file.endswith((".jsonl", ".log"))):
        raise ConfigError("audit.file must be a file name next to this config, ending in .jsonl or .log")
    return AuditSettings(file=file,
                         log_views=bool(raw.get("log_views", True)))


_ALERT_KEYS = {"name", "lead", "type", "severity", "title", "summary", "dedup_key", "declare_when", "resolve_when",
               "auto_resolve", "private"}


def _alert_sources(raw, types, severities) -> tuple[AlertSource, ...]:
    from jinja2 import TemplateSyntaxError
    from jinja2.sandbox import SandboxedEnvironment

    env = SandboxedEnvironment()
    out = []
    for i, item in enumerate(_list(raw, "alert_sources")):
        item = _mapping(item, f"alert_sources[{i}]")
        unknown = set(item) - _ALERT_KEYS
        if unknown:
            raise ConfigError(f"alert_sources[{i}]: unknown keys {sorted(unknown)}")
        name = slugify(str(item.get("name") or ""))
        where = f"alert_sources.{name or i}"
        if not name:
            raise ConfigError(f"{where} needs a name (it becomes /api/v1/alerts/<name>)")
        for key in ("lead", "type", "severity"):
            if not item.get(key):
                raise ConfigError(f"{where}.{key} is required")
        values = {k: str(item[k]) for k in _ALERT_KEYS - {"name", "auto_resolve", "private"} if item.get(k) is not None}
        for key, text in values.items():
            try:
                env.parse(text)
            except TemplateSyntaxError as exc:
                raise ConfigError(f"{where}.{key}: template error: {exc}") from None
        if "{" not in values["type"] and slugify(values["type"]) not in {t.slug for t in types}:
            raise ConfigError(f"{where}.type {values['type']!r} is not one of incident_types")
        if "{" not in values["severity"] and values["severity"] not in {s.slug for s in severities}:
            raise ConfigError(f"{where}.severity {values['severity']!r} is not one of severities")
        if "{" not in values["lead"] and not _SLACK_USER_ID.match(values["lead"]):
            raise ConfigError(f"{where}.lead must be a Slack user ID (U...)")
        if "{" not in values["type"]:
            values["type"] = slugify(values["type"])
        out.append(AlertSource(name=name, auto_resolve=bool(item.get("auto_resolve", False)),
                               private=bool(item.get("private", False)), **values))
    if len({a.name for a in out}) != len(out):
        raise ConfigError("alert_sources has two sources with the same name")
    return tuple(out)


def _api(raw) -> ApiSettings:
    raw = _mapping(raw, "api")
    unknown = set(raw) - {"enabled", "host", "port"}
    if unknown:
        raise ConfigError(f"api: unknown keys {sorted(unknown)}")
    return ApiSettings(
        enabled=bool(raw.get("enabled", False)),
        host=str(raw.get("host", "127.0.0.1")),
        port=_int(raw.get("port"), "api.port", 8080, 1),
    )
_TYPE_KEYS = {"name", "channel_slug", "invite_users", "invite_groups", "bookmarks", "zoom", "private"}
_SLACK_USER_ID = re.compile(r"^[UW][A-Z0-9]{5,}$")
_SLACK_CHANNEL_ID = re.compile(r"^[CG][A-Z0-9]{5,}$")
_EMOJI = re.compile(r"^:[a-z0-9_+'-]{1,60}:$")


def _mapping(raw, where: str) -> dict:
    if raw is None:
        return {}
    if not isinstance(raw, dict):
        raise ConfigError(f"{where} must be a mapping")
    return raw


def _list(raw, where: str) -> list:
    if raw is None:
        return []
    if not isinstance(raw, list):
        raise ConfigError(f"{where} must be a list")
    return raw


def _links(raw, where: str) -> tuple[Link, ...]:
    out = []
    for i, item in enumerate(_list(raw, where)):
        if not isinstance(item, dict) or not item.get("title") or not item.get("url"):
            raise ConfigError(f"{where}[{i}] needs a title and a url")
        url = str(item["url"]).strip()
        if not url.startswith(("https://", "http://")):
            raise ConfigError(f"{where}[{i}].url must start with https:// or http://")
        out.append(Link(str(item["title"]).strip(), url))
    return tuple(out)


def _users(raw, where: str) -> tuple[str, ...]:
    out = []
    for item in _list(raw, where):
        value = str(item).strip()
        if not (_SLACK_USER_ID.match(value) or "@" in value.lstrip("@")):
            raise ConfigError(
                f"{where}: {value!r} must be a Slack user ID (U...) or an email address; "
                "Slack @handles are not unique, so they are not accepted"
            )
        out.append(value)
    return tuple(out)


def _choices(raw, where: str, default: tuple[Choice, ...]) -> tuple[Choice, ...]:
    if raw is None:
        return default
    if where == "roles" and raw == []:
        return ()
    out = []
    for i, item in enumerate(_list(raw, where)):
        if isinstance(item, str):
            item = {"name": item}
        if not isinstance(item, dict) or not item.get("name"):
            raise ConfigError(f"{where}[{i}] needs a name")
        unknown = set(item) - {"slug", "name", "emoji"}
        if unknown:
            raise ConfigError(f"{where}[{i}]: unknown keys {sorted(unknown)}")
        name = str(item["name"]).strip()
        slug = slugify(str(item.get("slug") or name))
        if not slug:
            raise ConfigError(f"{where}[{i}] needs a slug made of letters or numbers")
        emoji = str(item.get("emoji") or "").strip()
        if emoji and not _EMOJI.match(emoji):
            raise ConfigError(f"{where}[{i}].emoji must be a Slack emoji code such as :red_circle:")
        out.append(Choice(slug, name, emoji))
    if not out:
        raise ConfigError(f"{where} needs at least one entry")
    if len({c.slug for c in out}) != len(out):
        raise ConfigError(f"{where} has two entries with the same slug")
    if any(c.slug == RESOLVED.slug for c in out) and where == "statuses":
        raise ConfigError("statuses must not include resolved; /ir resolve sets it")
    if where == "roles":
        if any(c.slug == "lead" for c in out):
            raise ConfigError("roles must not include lead; the Incident Lead is built in")
        if len(out) > 6:
            raise ConfigError("roles can have at most 6 entries")
    return tuple(out)


def _types(raw) -> tuple[IncidentType, ...]:
    if raw is None:
        return DEFAULT_TYPES
    out = []
    for key, spec in _mapping(raw, "incident_types").items():
        where = f"incident_types.{key}"
        spec = _mapping(spec, where)
        unknown = set(spec) - _TYPE_KEYS
        if unknown:
            raise ConfigError(f"{where}: unknown keys {sorted(unknown)}")
        slug = slugify(str(key))
        if not slug:
            raise ConfigError(f"{where}: the key must contain letters or numbers")
        out.append(
            IncidentType(
                slug=slug,
                name=str(spec.get("name") or str(key).replace("_", " ").title()),
                channel_slug=slugify(str(spec.get("channel_slug") or slug)) or slug,
                invite_users=_users(spec.get("invite_users"), f"{where}.invite_users"),
                invite_groups=tuple(str(g).strip().lstrip("@") for g in _list(spec.get("invite_groups"), f"{where}.invite_groups")),
                bookmarks=_links(spec.get("bookmarks"), f"{where}.bookmarks"),
                zoom=bool(spec.get("zoom", True)),
                private=bool(spec.get("private", False)),
            )
        )
    if not out:
        raise ConfigError("incident_types needs at least one type")
    return tuple(out)


def _int(raw, where: str, default: int, minimum: int) -> int:
    if raw is None:
        return default
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < minimum:
        raise ConfigError(f"{where} must be a whole number of at least {minimum}")
    return raw


def parse_config(data) -> Config:
    data = _mapping(data, "config")
    unknown = set(data) - _TOP_KEYS
    if unknown:
        raise ConfigError(f"unknown top-level keys {sorted(unknown)}")

    command = str(data.get("slash_command", "/ir"))
    if not re.fullmatch(r"/[a-z0-9_-]{1,31}", command):
        raise ConfigError("slash_command must be one lowercase word starting with /, e.g. /ir")

    channel = _mapping(data.get("channel"), "channel")
    unknown = set(channel) - {"prefix", "date_format", "timezone", "private", "set_topic"}
    if unknown:
        raise ConfigError(f"channel: unknown keys {sorted(unknown)}")
    tz = str(channel.get("timezone", "UTC"))
    try:
        ZoneInfo(tz)
    except Exception as exc:
        raise ConfigError(f"channel.timezone {tz!r} is not a known time zone") from exc

    announce = data.get("announce_channel")
    if announce and not _SLACK_CHANNEL_ID.match(str(announce)):
        raise ConfigError("announce_channel must be a Slack channel ID (C...), not a name")

    types = _types(data.get("incident_types"))
    default_type = data.get("default_incident_type")
    if default_type and slugify(str(default_type)) not in {t.slug for t in types}:
        raise ConfigError(f"default_incident_type {default_type!r} is not one of incident_types")

    zoom = _mapping(data.get("zoom"), "zoom")
    severities = _choices(data.get("severities"), "severities", DEFAULT_SEVERITIES)
    custom = _custom_fields(data.get("custom_fields"), types, severities)
    roles = _choices(data.get("roles"), "roles", DEFAULT_ROLES)
    config = Config(
        slash_command=command,
        identifier_prefix=str(data.get("identifier_prefix", "IR")).strip() or "IR",
        channel_prefix=str(channel.get("prefix", "ir")),
        channel_date_format=str(channel.get("date_format", "%Y-%m-%d")),
        private_channels=bool(channel.get("private", True)),
        set_channel_topic=bool(channel.get("set_topic", True)),
        timezone=tz,
        announce_channel=str(announce) if announce else None,
        severities=severities,
        statuses=_choices(data.get("statuses"), "statuses", DEFAULT_STATUSES),
        roles=roles,
        incident_types=types,
        default_incident_type=slugify(str(default_type)) if default_type else None,
        default_next_update_minutes=_int(data.get("default_next_update_minutes"), "default_next_update_minutes", 60, 1),
        reminder_minutes_before=_int(data.get("reminder_minutes_before"), "reminder_minutes_before", 0, 0),
        pin_kickoff_message=bool(data.get("pin_kickoff_message", True)),
        zoom=ZoomSettings(
            enabled=bool(zoom.get("enabled", False)),
            topic=str(zoom.get("topic", ZoomSettings.topic)),
            user=str(zoom.get("user", ZoomSettings.user)),
        ),
        default_bookmarks=_links(data.get("default_bookmarks"), "default_bookmarks"),
        webhooks=_webhooks(data.get("webhooks")),
        connections=_connections(data.get("connections")),
        api=_api(data.get("api")),
        web=_web(data.get("web")),
        audit=_audit(data.get("audit")),
        retrospectives=_retros(data.get("retrospectives"), severities),
        managed_by=_managed_by(data.get("managed_by")),
        runbooks=_runbooks(data.get("runbooks"), types, severities, roles),
        forms=_forms(data.get("forms"), custom, types, severities),
        form_layout=_form_layout(data.get("form_layout"), custom),
        ai=_ai(data.get("ai")),
        alert_sources=_alert_sources(data.get("alert_sources"), types, severities),
        update_overdue_minutes=_int(data.get("update_overdue_minutes"), "update_overdue_minutes", 5, 0),
        custom_fields=custom,
        workflows_dir=str(data.get("workflows_dir") or "workflows"),
    )
    own = config.own_secrets()
    for conn in config.connections:
        clash = sorted(set(conn.secrets) & own)
        if clash:
            raise ConfigError(f"connections.{conn.name}.secrets: {clash} hold FirstResponder's own credentials and "
                              "can never be sent by a workflow")
    return config


def load_config(path: str) -> Config:
    with open(path, encoding="utf-8") as fh:
        return parse_config(yaml.safe_load(fh))
