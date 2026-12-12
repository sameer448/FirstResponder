# FirstResponder: implementation review

State of the code as of 2026-12-07, branch `metrics-runbooks-integrations`
(commit `a5662aa`, version 0.10.0). This document describes what is built,
how it fits together, what has and has not been verified, and the points that
most need a reviewer's eye.

---

## 1. What it is

FirstResponder is a self-hosted incident management tool built around Slack,
in the spirit of Rootly or incident.io. Someone declares an incident in Slack;
FirstResponder opens a channel, invites the right people, keeps the timeline,
prompts for updates, runs automation written in YAML, and tracks follow-ups and
retrospectives. A web UI and a REST API sit on the same data.

- **Language and stack:** Python 3.12, Slack Bolt (Socket Mode), SQLAlchemy 2
  with Alembic migrations, FastAPI with server-rendered Jinja templates,
  SQLite by default or PostgreSQL (`psycopg`).
- **No public URL needed:** Slack uses Socket Mode, so the bot connects out to
  Slack. The web UI and API listen locally unless deployed behind a proxy.
- **Size:** about 10,900 lines in `firstresponder/` (largest modules:
  `web/app.py` 1,568, `config.py` 1,091, `workflows.py` 965, `db.py` 876,
  `service.py` 663).
- **Tests:** 226 tests across 17 files, all passing
  (`.venv\Scripts\python -m unittest` from the repo root). Tests use fakes
  for Slack, HTTP services and the model; nothing calls the network.

## 2. Architecture

```
Slack (Socket Mode) ─┐                       ┌─ outbound webhooks (signed, retried)
Web UI (FastAPI) ────┼─> IncidentService ─> EventBus ─┼─ workflow engine (YAML) ─> actions
REST API (FastAPI) ──┤        │                       └─ scheduler (overdue updates, schedules)
Alert intake ────────┘        v
                         Repository (SQLAlchemy) ─> SQLite / PostgreSQL
```

- **`service.py` (`IncidentService`)** is the single entry point for every
  change: declare, update, resolve, roles, notes, tasks, custom fields. Slack
  handlers, the web UI, the API and workflow actions all go through it, so
  rules and audit behavior are the same whatever the source.
- **`events.py`** defines the event types and publishes each change to the
  event log. The workflow engine, webhooks and scheduler consume these events.
- **`db.py`** holds the models and a `Repository` class. Datetimes are
  normalized to UTC on read (`_fix*` helpers) so SQLite and PostgreSQL behave
  the same.
- **`config.py`** parses and validates `firstresponder.yaml`: incident types,
  severities, statuses, roles, custom fields, forms, runbooks, alert sources,
  SSO, AI settings and `managed_by`. Invalid config fails loudly at load.
- **`settings_store.py`** reads and writes the YAML from the web settings
  editor, keeps a revision history, and refuses all writes when the config is
  managed in git.

### Modules at a glance

| Area | Modules |
|---|---|
| Slack | `slack_app.py`, `commands.py` (`/ir …`), `forms.py` (modals), `messages.py` (Block Kit), `naming.py` |
| Core | `service.py`, `events.py`, `db.py`, `migrate.py`, `migrations/versions/0001…0009` |
| Config | `config.py`, `fields.py`, `customforms.py`, `settings_store.py` |
| Automation | `workflows.py` (engine and actions), `scheduler.py`, `wftest.py` (scenario tests, impact report) |
| Features | `runbooks.py`, `metrics.py`, `retros.py`, `retro.py`, `alerts.py`, `zoom.py`, `ai.py` |
| Access | `web/auth.py`, `sso.py`, `apikeys.py`, `audit.py` |
| Interfaces | `web/app.py` and `web/templates/`, `api.py`, `webhooks.py`, `__main__.py` (CLI) |

## 3. Features

### 3.1 Incident lifecycle (Slack)
- **Declare** with `/ir new` (modal) or from the API or an alert: a private or
  public channel is created and named from a pattern, responders are invited
  by incident type, bookmarks and an optional Zoom link are added, and a
  kickoff message is pinned with buttons.
- **Run the incident:** status updates on a cadence (with reminders and an
  `incident.update_overdue` event when one is late), severity and status
  changes, roles (lead and custom roles), notes, timeline, follow-up tasks,
  custom fields and forms.
- **Resolve:** records the resolution and offers a retrospective.
- **Slash commands:** `new`, `update`, `resolve`, `roles`, `lead`, `note`,
  `timeline`, `tasks`, `task`, `form`, `runbook`, `run` (workflows),
  `summary`, `retro`, `help`.

### 3.2 Custom fields and forms
- Typed custom fields (text, select, multi-select, user, number, date and
  others), shown conditionally by type or severity.
- Named custom forms that can be filled in at any stage, or **requested** from
  a person with a due time (`form.requested` and `form.submitted` events).

### 3.3 Workflows as YAML
- Each workflow has triggers (any event type, or `schedule`), `when` rules,
  and steps. Steps use sandboxed Jinja templates with strict checks.
- **Actions:**

  | Action | What it does |
  |---|---|
  | `slack.post_message`, `slack.dm`, `slack.invite`, `slack.add_bookmark` | Slack messaging and channel membership |
  | `incident.add_note`, `incident.set_field`, `incident.assign_role`, `incident.add_task`, `incident.request_form`, `incident.attach_runbook` | Change the incident |
  | `pagerduty.event` | PagerDuty Events API v2 trigger, acknowledge or resolve |
  | `opsgenie.alert` | Opsgenie create, acknowledge or close by alias; US or EU |
  | `jira.create_issue`, `linear.create_issue` | Create an issue, post and bookmark the link, optionally save the key to a field |
  | `http.request` | Generic outbound HTTP call |

- **Safety and operability:** `once_per_incident`, a run log in the database
  and the web UI, `workflows dry-run`, and secrets referenced by environment
  variable name (`*_env`), never written in YAML.
- **Testing workflows:** `workflows test` runs scenario files
  (`workflow-tests/*.yaml`) without sending anything; `workflows impact`
  produces a Markdown report of which workflows a config change affects, used
  as a pull request comment.

### 3.4 Runbooks (new in 0.10)
- Defined under `runbooks:` with either `steps` or `sections` of steps. Each
  step can have an `assignee` (`lead` or `role:<slug>`) and `due_in_minutes`.
- **Attaching** turns steps into `Task` rows tagged with `runbook` and
  `section`, posts the checklist with a "Tick off steps" button, invites the
  assignees, bookmarks the full runbook URL, and publishes `runbook.attached`.
- **Ways to attach:** automatically (`auto_attach` with `when` on types or
  severities, checked on declare and on severity change), `/ir runbook <id>`,
  the incident's Runbooks tab in the web UI, the API, or the
  `incident.attach_runbook` workflow action.
- A runbook attaches at most once per incident. Assignees are resolved when it
  is attached; a later role change does not reassign existing steps.

### 3.5 Metrics (new in 0.10)
- `metrics.py` holds pure functions shared by the web page, the CSV export
  and `GET /api/v1/metrics`, so all three report the same numbers.
- **Periods:** 30, 90, 180 or 365 days, filtered by type and severity.
- **Measures:**
  - incidents declared, compared with the previous period;
  - median and 90th-percentile time to resolve (nearest-rank percentile);
  - median time to first update, and the share of incidents with an overdue
    update;
  - follow-ups done and past due;
  - retrospectives completed or skipped, and the lag from resolve to retro;
  - incidents open now, and the oldest open one.
- **Breakdowns:** weekly series (monthly beyond 90 days, in the configured
  timezone), and tables by severity, type and runbook.
- **Charts:** server-rendered SVG with no inline styles (strict CSP), each
  with a table view.
- **Privacy:** private incidents count only for viewers, or API keys, allowed
  to see them.

### 3.6 Retrospectives and AI assistance
- Retrospectives run in the incident channel: questions are collected from
  responders, and the facilitator completes or skips the retro. The result
  exports as Markdown.
- **AI is optional and off by default.** It produces two drafts, a catch-up
  for someone joining and a retro summary, through the Anthropic API or Amazon
  Bedrock.
- **Before anything is sent,** people become `person-N`, email and IP
  addresses are replaced, and anything that looks like a secret is removed.
  Private incidents are excluded unless configured otherwise. The model has
  no tools, and its output is text a person reviews.

### 3.7 Alerts, webhooks and API
- **Alert intake:** `POST /api/v1/alerts/<source>` with a write key. Templates
  per source map the alert to an incident; alerts with the same dedup key are
  added to the open incident instead of declaring again.
- **Outbound webhooks:** every event is sent as JSON, signed with HMAC-SHA256
  over the timestamp and body. Deliveries are queued in the database and
  retried after 30s, 2m, 10m, 1h and 6h.
- **REST API (`/api/v1`):** config, incidents, timeline, events, workflows and
  runs, updates, notes, roles, tasks, retrospective, alerts, forms, runbooks,
  metrics and resolve.
- **API keys:** `fr_` plus 43 random characters. Only a SHA-256 hash is stored.
  Keys are read-only unless created with write access, and see private
  incidents only if created with `--private`.

### 3.8 Web UI
- **Pages:** dashboard, incidents list and detail (timeline, tasks, forms,
  runbooks, retro), follow-ups, workflow runs, metrics, account, and admin
  settings.
- **Admin settings:** general, catalog, types, fields, workflows editor,
  webhooks, API keys, users, alert sources, audit log with CSV export, raw
  YAML, and history with revisions.
- **Roles:** `viewer` (read), `responder` (add notes and tasks), `admin`
  (everything).
- **Sign-in:** local passwords hashed with scrypt, or SSO with OpenID Connect
  (Slack, Okta, Entra ID, Google and others) using PKCE, state and nonce.
- **Hardening:** a strict Content-Security-Policy (no inline scripts or
  styles), a CSRF token on every form, and an audit log of administrative
  actions and exports. CSV exports guard against spreadsheet formula
  injection.

### 3.9 Config as code (0.9)
- `managed_by: {source: git, repository, branch}` makes the web settings
  read-only: a banner is shown, the forms are disabled, and the store refuses
  writes.
- **Starter files** live in `examples/config-as-code/` and in the private
  template repository `sameer448/firstresponder-config`.
- **GitHub Actions:**
  - validate the config and run workflow tests;
  - post an impact comment on each pull request;
  - deploy over SSH, or to AWS ECS via OIDC, with staging before production.
- **GitLab CI:**
  - the same checks and impact note;
  - deploy to ECS through `id_tokens` OIDC;
  - production is a manual job;
  - the deploy checks the running task definition, so a silent rollback fails
    the job.
- **Example governance workflow:** `material-escalation.yaml` escalates when a
  materiality form says the incident is material. It messages counsel and the
  CISO, invites them, adds a 72-hour task and records a note. It comes with
  scenario tests.

## 4. Data model

The main tables are `incidents`, `timeline_events`, `incident_roles`,
`events`, `webhook_deliveries`, `workflow_runs`, `api_keys`, `tasks`,
`users`, `web_sessions`, `config_revisions`, `audit_entries`, `alerts`,
`retros`, `retro_responses`, `form_requests` and `form_submissions`.

Migrations `0001` to `0009` are applied at startup and with
`python -m firstresponder migrate`. Migration `0009` adds `tasks.runbook`
(indexed) and `tasks.section`, using batch mode for SQLite.

## 5. Running it

```
python -m firstresponder                 # Slack bot, scheduler, webhooks, web UI and API
python -m firstresponder migrate
python -m firstresponder user create NAME --role admin --generate
python -m firstresponder apikey create NAME [--write] [--private]
python -m firstresponder workflows check | test | impact | dry-run
```

- **Configuration:** `firstresponder.yaml`; see `firstresponder.example.yaml`
  for every option.
- **Secrets:** go in `.env`, which is not committed: Slack tokens, API keys
  for integrations, and the optional `ANTHROPIC_API_KEY`.
- **Locally:** running now with the web UI at http://127.0.0.1:8790.

## 6. Verification status

| Area | Status |
|---|---|
| Unit and integration tests | 226 passing, using fakes; no network or model calls |
| Web UI | Smoke test renders 65 pages with no errors and no inline styles; metrics and runbooks pages checked in screenshots |
| Slack | Bot running against a test workspace; Socket Mode connected on 0.10 |
| Database migration 0009 | Applied to the local database (backup kept as `firstresponder.db.bak-0.9`) |
| Opsgenie, Linear, Jira, PagerDuty actions | Tested against local fake servers only, not real accounts |
| GitHub Actions pipelines | Files lint-checked and parsed; not run end to end |
| GitLab pipeline | Lint-checked and its helper scripts tested; **never run on a real GitLab instance** |
| ECS deploy | Written and reviewed; **not run against AWS** |
| AI assistance | Tested with a fake client; redaction covered by tests |

## 7. Points for the reviewer

**Security**
1. **SSO ID tokens:** the signature is not verified. The token comes straight
   from the provider's token endpoint over verified TLS, which OIDC Core
   3.1.3.7 allows; issuer, audience, expiry and nonce are checked. Decide
   whether JWKS signature checking is wanted anyway.
2. **Slack tokens:** they were exposed in an earlier chat session, and
   rotation has not been confirmed. Rotate them before any wider use.
3. **`http.request` workflow action:** it can call any URL that a config
   author writes. In git-managed mode that is controlled by review and
   CODEOWNERS; in web-managed mode any admin can do it. Consider an allowlist
   of hosts.
4. **Alert content is untrusted.** Templates are sandboxed and their output is
   validated. Check the alert-to-incident path for anything that reaches Slack
   unescaped.
5. **AI redaction is pattern-based.** It catches emails, IP addresses and
   common secret formats, not every kind of sensitive text. It is off by
   default.

**Correctness and design**
6. **Metrics scale:** metrics load all visible incidents, tasks and retros
   into memory and compute in Python (`repo.tasks(limit=1_000_000)`). This is
   fine for thousands of incidents; past that, aggregate in SQL.
7. **What metrics count:** time to resolve covers incidents declared in the
   period, so recent unresolved incidents are left out of the median rather
   than counted as open-ended. The page's "How these are measured" section
   states this; confirm it is the definition you want.
8. **Runbook assignees** are fixed when the runbook is attached (section 3.4).
9. **Auto-attach** runs on declare and on severity change, not on a change of
   incident type.
10. **`service.py` and `web/app.py` are large.** The web app especially would
    benefit from being split into routers.

**Product and operations**
11. **Opsgenie:** Atlassian has stopped selling it and has announced end of
    support around April 2027. Confirm the dates before relying on it;
    PagerDuty and Linear are unaffected.
12. **Unmerged stack:** the changes are on stacked pull requests, which must
    merge in order: #9 (custom forms), then #10 (managed in git), then #11
    (metrics, runbooks, integrations). The template repository has PR #1
    (GitLab and materiality). Its `FIRSTRESPONDER_REF` points at a branch
    until a release tag (v0.9.0 or v0.10.0) exists.
13. **Not built yet:**
    - computed fields and nested conditions;
    - status page;
    - Google Meet;
    - Microsoft Teams;
    - regulatory clocks (GDPR, SEC, HIPAA), deferred on purpose.

## 8. Where to start reading

1. `firstresponder/service.py`: every state change.
2. `firstresponder/config.py`: the config schema and its validation.
3. `firstresponder/workflows.py`: the engine and the actions, including
   outbound calls.
4. `firstresponder/web/app.py` and `web/auth.py`: the web surface, CSP, CSRF
   and roles.
5. `firstresponder/api.py` and `apikeys.py`: the API surface and key scopes.
6. `firstresponder/ai.py`: redaction and what is sent to a model.
7. `docs/config-as-code.md` and `examples/config-as-code/`: the deployment
   model.
