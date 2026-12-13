# Changelog

Each version upgrades its database on its own at start-up (Alembic
migrations); back up the database before upgrading.

## Unreleased

### Setup in the browser, then a checklist
- **A setup page:** started without Slack tokens, FirstResponder serves a
  setup page instead of exiting. It prints the address and a one-time setup
  code; ten wrong codes lock the page until a restart.
- **Two steps,** modelled on hosted incident tools:
  1. connect Slack: one click creates the app from the manifest, and the
     tokens are checked on the spot;
  2. create your login.

  FirstResponder then starts with the general starter and the browser's
  time zone, without a restart. If 8080 is taken, the next free port is used
  and saved.
- **A "Getting started" checklist** on the dashboard for administrators:
  - a practice incident started from the web, which can link your login to
    your Slack account and send a welcome guide;
  - one-click `#incidents` announcement channel;
  - review incident types, or switch to the security team template while
    nothing is customised;
  - choose who responds to each kind of incident;
  - connect paging;
  - invite teammates.

  Progress is kept in a new `app_state` table (migration 0012), and the
  checklist can be dismissed.
- **Settings → Incident types** has a picker of Slack workspace members for
  who is invited, plus emails or IDs for anyone else.
- **The command-line setup** no longer asks for one list of people for every
  incident; its `--invite` option is gone.
- **Clear messages** instead of tracebacks when FirstResponder is started
  with Python older than 3.12, or without its packages installed.

## 0.12.0 (2026-12-13)

First public preview: the security and reliability fixes below, CI on SQLite
and PostgreSQL, and a published container image
(`ghcr.io/sameer448/firstresponder:0.12`).

### Project
- **CI:** tests on SQLite and PostgreSQL, Docker image checks, and
  multi-arch images published to `ghcr.io` on release tags.
- **Open-source files:** `SECURITY.md`, `CONTRIBUTING.md`, a code of
  conduct, and issue and pull request templates.

### Security
- **Connections:** a workflow step can send a secret only through a named
  connection (`connections:` in `firstresponder.yaml`) that lists it, and only
  to URLs under that connection's base.
  - `jira.create_issue` sends its keys only to `*.atlassian.net`, unless a
    connection says otherwise.
  - FirstResponder's own secrets (Slack tokens, the database address, the AI
    key, the SSO and webhook secrets) can never be sent by a workflow.
- **No internal destinations:** outbound calls from workflows and webhooks
  must reach a public internet address. The check uses the address actually
  connected to, so DNS tricks do not get around it. Private-network targets
  need `allow_private_network: true` on the connection or webhook. Proxy
  settings in the environment are ignored.

- **Single sign-on verifies ID token signatures** with the provider's
  published keys (JWKS, cached and refetched on key rotation). Only
  asymmetric algorithms the provider advertises are accepted; unsigned and
  HMAC tokens are refused. The not-before time (`nbf`) is also checked. New
  dependency: `PyJWT[crypto]`.

### Workflow runs
- **Late retries are cancelled after a resolve.** A retry or resume of a run
  queued while the incident was open is cancelled once the incident is
  resolved, so a delayed page or ticket cannot fire after the incident is
  over.
- **Switching a workflow off or removing it cancels its waiting runs.**
  Workers also check before every step.
- **Cancel:** waiting runs can be cancelled from Workflow runs or with
  `POST /api/v1/workflow_runs/{id}/cancel`. New status: `cancelled`.
- **Crash loops stop:** a safe-to-repeat step that is interrupted on every
  attempt stops being repeated once it reaches its retry limit, and waits for
  a person.

**Upgrading:** an `http.request` step with `headers_from_env` now needs a
`connection`. A webhook to `http://localhost` or another internal address
needs `allow_private_network: true`. FirstResponder refuses to start, and
names the step, until you add them.

## 0.11.0 (2026-12-13)

### Ready on install
- **`python -m firstresponder setup`**, a guided first run:
  - a link that creates the Slack app with the manifest filled in;
  - checks of both tokens and their permissions with Slack;
  - the general or security starter, your time zone and default invitees;
  - writes `firstresponder.yaml`, `workflows/` and `.env` without
    overwriting existing files;
  - creates the first web UI admin, and sends a welcome message in Slack.

  `--yes` runs it without questions.
- **`python -m firstresponder doctor`** checks the settings, workflows,
  required secrets, Slack tokens and permissions, the database and the web
  UI accounts, and says how to fix each problem.
- **Starter packs** that work as installed: **general** (outage, security,
  data, other) and **security**. The security pack adds phishing, compromised
  account, ransomware, data breach, a Legal role, breach-assessment and
  materiality forms, and escalation of material incidents to Legal. Each
  pack includes runbooks and Slack-only workflows, and PagerDuty paging ships
  switched off with instructions.
- **No settings yet:** FirstResponder starts from the general starter, and
  missing Slack tokens point to `setup`.
- **The web UI is on** in the starter settings.
- **Practice incidents:** `/ir drill` (or `"drill": true` in the API).
  - Only the declarer is invited; there is no bridge and no announcement.
  - Workflow steps that reach outside Slack (PagerDuty, Opsgenie, Jira,
    Linear, `http.request`) are skipped.
  - The incident is marked PRACTICE and left out of the metrics.
  - Webhooks and the API carry `"drill": true`.

### Reliable workflow runs
- **Runs are queued in the database** in the same transaction that marks the
  event handled. Worker threads execute them, and a restart resumes a run at
  the step where it stopped, without repeating finished steps. Events stored
  just before a crash (under 6 hours old) are picked up again.
- **Temporary failures are retried** with backoff (about 10 s, 1 min, 5 min,
  or `Retry-After`).
  - Rate limits are retried for any action.
  - Server errors and timeouts are retried only for actions that are safe to
    repeat: PagerDuty, Opsgenie, invites, set field, assign role, attach
    runbook, and `http.request` with `safe_to_repeat: true`.
  - New step option `retries: 0-5` (default 2).
- **A step cut off mid-way** that is not safe to repeat stops the run as
  **needs attention**. Responders choose retry, skip or stop under Workflow
  runs, or through `POST /api/v1/workflow_runs/{id}/resolve`.
- **`once_per_incident`** holds even when two events arrive at once.
- **Runs keep the workflow** as it was when they were queued.
- **New endpoint** `GET /api/v1/workflow_runs/{id}`. Runs also show
  `next_step` and `next_attempt_at`.

### Docker
- **`docker-compose.yml` uses SQLite** in a volume and needs no edits.
  Postgres is in `docker-compose.postgres.yml`.
- **`.env` is read from next to the settings file** (`config/.env`), as well
  as from the current folder.
- **New `.dockerignore`**, which keeps secrets and data out of builds.

### Migrations
- **`0010`:** durable runs. Existing events are marked handled. Runs that
  were `running` become `interrupted` and are not run again.
- **`0011`:** `incidents.is_drill`.

### Upgrading a Docker install that used Postgres (0.10 and earlier)
The default compose file no longer starts Postgres. To keep your data:

1. Create `config/postgres.env` with `POSTGRES_PASSWORD=<your current password>`.
2. Add `DATABASE_URL=postgresql+psycopg://firstresponder:<password>@db/firstresponder`
   to the `.env` next to `docker-compose.yml`.
3. Add `COMPOSE_FILE=docker-compose.yml:docker-compose.postgres.yml` to that
   same `.env`, so every `docker compose` command, and the config-as-code
   deploy script, includes Postgres.
4. Run `docker compose up -d`, then `docker compose exec firstresponder python -m firstresponder doctor`.

## 0.10.0 (2026-12-07)
- **Metrics page**, with a CSV and API export:
  - incidents declared;
  - median and 90th-percentile time to resolve, and time to first update;
  - how often updates were overdue;
  - follow-ups done and past due, and retrospectives completed;
  - weekly or monthly charts, and tables by severity, type and runbook.
- **Runbooks:** checklists whose steps become assigned, due follow-up tasks.
  They can attach automatically by type or severity, or through
  `/ir runbook`, the web UI, the API or a workflow step.
- **New workflow actions:** `opsgenie.alert` and `linear.create_issue`.
- **Fixed:** CSV exports wrote `'` into empty cells.

## 0.9.0 (2026-12-07)
- **`managed_by: git`** makes the web settings read-only, so changes go
  through pull requests.
- **Config-as-code pipelines:**
  - GitHub Actions and GitLab CI that validate, run workflow tests and post
    an impact comment on each pull request;
  - deploys over SSH or to AWS ECS (Fargate) with OIDC, staging first;
  - a materiality escalation example.

## 0.8.0 (2026-12-04)
- **Custom forms,** filled in at any stage, requested from a person with a
  due time, or laid out with sections.
- **Workflow testing:** strict template checks, scenario tests
  (`workflows test`), and an impact report for pull requests
  (`workflows impact`).

## 0.7.0 (2026-12-04)
- **Retrospectives** run in the incident channel.
- **Optional AI assistance:** catch-ups and retrospective summaries, with
  data redacted before sending and drafts only.
- **Config-as-code guide** and CI/CD starter files.

## 0.6.0 (2026-12-03)
- Single sign-on (OIDC).
- Audit log.
- Private incidents.
- Alert intake from monitoring tools.
- PagerDuty and Jira actions.
- Scheduled workflows, and escalation of overdue updates.
- Web UI refresh.

## 0.5.0 (2026-12-02)
- Web UI: dashboard, incidents, tasks, retrospective drafts, a settings
  editor and users.
- Follow-up tasks.
- Redesigned Slack messages.

## 0.4.0 (2026-12-02)
- Workflows as YAML: triggers, conditions, actions, templates, a run log and
  dry runs.

## 0.3.0 (2026-12-02)
- Custom fields and conditional forms.

## 0.2.0 (2026-12-02)
- Slack-native incident management:
  - declare an incident with a private channel and invites by type;
  - bookmarks, a Zoom bridge and a pinned kickoff message;
  - updates and reminders, roles, notes, a timeline and resolve;
  - an event log, signed webhooks and a REST API.
