# FirstResponder architecture

How FirstResponder 0.12.0 works inside, module by module, for people changing
the code. [implementation-review.md](implementation-review.md) gives the
overview, what has been verified and the open questions; the
[README](../README.md) covers using it; [CHANGELOG.md](../CHANGELOG.md) lists
what changed in each version.

---

## 1. Process and threads

`python -m firstresponder` (`__main__.cmd_run`) runs everything in one
process.

1. **Configuration and secrets:**
   - load `.env` from the current folder and from next to the settings file
     (variables already set in the environment win);
   - stop with "run `setup`" if the Slack tokens are missing;
   - if there is no settings file, write the general starter
     (`onboarding.install_starter`);
   - parse `firstresponder.yaml`;
   - load and validate every workflow file;
   - apply database migrations (SQLite `firstresponder.db` by default,
     `/data/firstresponder.db` in Docker, or `DATABASE_URL`).

   Any error stops startup with a message naming the file and the key.
2. **Slack:** build the Slack Bolt app and look up the bot's own user ID
   (`auth.test`).
3. **Objects and how they connect:**

   ```
   EventBus(repo, config, webhook_routes)
   IncidentService(config, repo, slack client, bot user, zoom, events=bus)
   WorkflowEngine(workflows, service)  ── subscribed to the bus
   service.retros   = RetroFlow(service)
   service.forms    = FormsFlow(service)
   service.runbooks = RunbookFlow(service)
   service.assistant = Assistant(...)      # AI; does nothing unless ai.enabled
   Audit(repo, file, log_views)
   Scheduler(service, engine).start()      # thread, ticks every 30 s
   engine.start()                          # 4 workflow worker threads
   WebhookDispatcher(repo, targets).start()  # thread, only if webhooks are set up
   ```
4. **Slack connection:** a Socket Mode handler connects out to Slack. If the
   API and the web UI are both off, it blocks here.
5. **Web server:** otherwise one FastAPI app holds both the REST API (when
   `api.enabled`) and the web UI (when `web.enabled`). Uvicorn serves it on
   `api.host:api.port` (127.0.0.1:8080 by default; 0.0.0.0 inside Docker).

**Threads at run time:**

| Thread | What it does |
|---|---|
| Socket Mode | receives Slack events, commands, button clicks and modal submissions; Bolt acknowledges within 3 s |
| Uvicorn | web UI and API requests |
| `workflow-*` (4 workers) | claim queued runs from the database and execute them; every 15 s one of them recovers expired leases and dispatches events a crash left behind |
| Scheduler | overdue updates, scheduled workflows, reminders (every 30 s) |
| Webhook dispatcher | sends queued webhook deliveries |

On shutdown the scheduler stops, the workflow workers hand their runs back
after the step in progress, the dispatcher stops, and the Socket Mode
handler closes.

## 2. Domain core

### 2.1 `IncidentService` (`service.py`)

Every change to an incident goes through this class, whichever interface it
comes from: Slack, the web UI, the API, a workflow or an alert. Each method
follows the same pattern:

1. validate against the config, and raise `IncidentError` with a message
   meant for people;
2. write to the repository, including a timeline row;
3. update Slack (the kickoff message, the channel topic, a post);
4. publish one event on the bus.

| Method | Notes |
|---|---|
| `declare(decl, user_id, actor)` | The bot creates the channel itself (private by construction for private incidents), named from the channel prefix, date, type and name. A drill (`decl.drill`) gets `drill` in its channel name, invites only the declarer, and skips the bridge and the announcement. Setup steps then run independently: inviting people by type (in batches of 1,000), bookmarks, a Zoom meeting, the pinned kickoff, the update reminder (`chat.scheduleMessage`, no more than 120 days ahead), runbook auto-attach. A failed step is posted as a setup note; the others still run. Publishes `incident.declared` and `incident.channel_created`. |
| `post_update(id, Update, actor)` | Status, severity, summary, next steps and the next update time. Publishes `incident.updated`, plus `status_changed` and `severity_changed` when those change. A severity change re-checks runbook auto-attach. |
| `set_lead`, `assign_roles` | Roles are stored in `incident_roles`. Publishes `lead_changed` and `roles_changed`. |
| `set_field(id, slug, value, actor)` | Validated by `fields.py` for the field's type. Publishes `custom_field_changed`. |
| `add_note` | Adds a timeline entry and publishes `note_added`. |
| `add_task`, `set_task_done`, `set_tasks_done` | Publishes `task.created`, `task.completed` and `task.reopened`. |
| `resolve(id, resolution, actor, custom_fields)` | Checks required resolve fields, sets `resolved_at`, cancels the reminder, offers a retrospective. Publishes `incident.resolved`. |
| `mark_update_overdue(id)` | Called by the scheduler. Posts a note and publishes `incident.update_overdue`. |

Identifiers are `<identifier_prefix>-<id>`, for example `INC-42`.

### 2.2 Events (`events.py`)

There are 20 event types:

```
incident.declared  incident.channel_created  incident.updated  incident.status_changed
incident.severity_changed  incident.lead_changed  incident.roles_changed  incident.note_added
incident.custom_field_changed  incident.resolved  incident.update_overdue
task.created  task.completed  task.reopened
retro.started  retro.skipped  retro.completed
form.requested  form.submitted  runbook.attached
```

`EventBus.publish(type, incident, actor, data)` works in four steps:

1. Rejects unknown types.
2. Takes a **snapshot** of the incident (`incident_dict`, the public shape
   shared by the API and webhooks). Consumers see the incident as it was when
   the event happened.
3. Stores the event in `events`. In the same transaction it queues one
   `webhook_deliveries` row per webhook subscribed to that type. Private
   incidents only reach webhooks that opted in to private events.
4. Calls each in-process subscriber (the workflow engine). A failing
   subscriber is logged and never breaks the change that published the event.

### 2.3 Persistence (`db.py`, `migrations/`)

- SQLAlchemy 2 typed models. `Repository` wraps every query, each in its own
  session.
- SQLite by default. PostgreSQL works through `DATABASE_URL`
  (`postgresql+psycopg://…`).
- SQLite returns naive datetimes, so the `_fix*` helpers turn every datetime
  back into UTC-aware values on read.
- Alembic migrations `0001` to `0011` run at startup and with `migrate`.
  SQLite column changes use batch mode.

| Table | Key columns |
|---|---|
| `incidents` | `name`, `summary`, `type_slug`, `severity_slug`, `status_slug`, `channel_id` (unique), `declared_by`, `lead_id`, `current_status`, `next_steps`, `next_update_at`, `zoom_url`, `reminder_id`, `kickoff_ts`, `update_count`, `resolution`, `custom_fields` (JSON), `is_private`, `is_drill`, `created_at`, `resolved_at` |
| `timeline_events` | `incident_id`, `at`, `kind` (declared, update, note, role, runbook, …), `actor`, `text` |
| `incident_roles` | (`incident_id`, `role_slug`) → `user_id` |
| `events` | `type`, `incident_id`, `actor`, `data` (JSON with the incident snapshot), `occurred_at`, `dispatched_at` (when the workflow engine queued its runs) |
| `webhook_deliveries` | `event_id`, `webhook`, `status` (pending, delivered, failed), `attempts`, `next_attempt_at`, `last_error` |
| `workflow_runs` | `workflow_id`, `trigger`, `event_id`, `incident_id`, `actor`, `status` (queued, running, succeeded, partial, failed, needs_attention, cancelled, interrupted), `steps` (JSON log), `started_at` (queued at), `finished_at`, `definition` and `context` (pinned at queue time), `next_step`, `available_at` (retry backoff), `lease_owner`, `lease_until`, `once_key`; unique (`event_id`, `workflow_id`) and `once_key` |
| `tasks` | `incident_id`, `title`, `assignee`, `due_at`, `created_by`, `created_at`, `done_by`, `done_at`, `runbook` (indexed), `section` |
| `api_keys` | `name`, `prefix`, `key_hash` (SHA-256), `can_write`, `can_read_private`, `last_used_at`, `revoked_at` |
| `users` | `username`, `password_hash` (scrypt), `role`, `disabled`, `email`, `sso_subject` (issuer\|sub, unique), `slack_user_id`, `last_login_at` |
| `web_sessions` | `token_hash` (SHA-256), `user_id`, `csrf`, `expires_at` |
| `config_revisions` | `target` (`config` or `workflows/<file>`), `actor`, `summary`, `content` |
| `audit_log` | `at`, `actor`, `action`, `target`, `ip`, `outcome` (ok, denied, failed), `detail` |
| `alerts` | `source`, `dedup_key`, `incident_id`, `action` (declared, grouped, resolved, ignored, failed), `detail`, `payload`, `received_at` |
| `retros`, `retro_responses` | One retro per incident: `status` (offered, collecting, review, complete, skipped), facilitator, due and reminder times, answers |
| `form_requests`, `form_submissions` | Who was asked to fill which form, by when, and what was submitted |

## 3. Configuration

### 3.1 Parsing (`config.py`)
- `parse_config(raw)` builds frozen dataclasses (`Config`, `IncidentType`,
  `Severity`, `Status`, `Role`, `FieldDef`, `FormDef`, `RunbookDef`,
  `AlertSource`, `WebConfig`, `SsoConfig`, `AiConfig`, `ManagedBy`, …).
- Unknown keys are errors. That catches typos such as `sevrity` instead of
  failing silently.
- Errors carry the full path, for example
  `runbooks[1].sections[0].steps[2].assignee`.
- Cross-references are checked: field and form slugs, role slugs used by
  runbook assignees, the types and severities in `when`, and unique IDs.

### 3.2 Changing settings while running (`runtime.py`, `settings_store.py`)
- **Saving from the web UI:** `SettingsStore` edits the YAML with
  `ruamel.yaml`, so comments and ordering survive. Files are written
  atomically (a temporary file, then `os.replace`), with an in-place fallback
  for files bind-mounted into a container.
- **History:** every save stores a `config_revisions` row. The first web edit
  also stores the file as it was before, so it can be restored.
- **Applying a save:** `Runtime.apply_config` / `reload_workflows` parse and
  validate everything first, then swap the config and workflows into the
  running service and engine. A bad save changes nothing.
- **Restart needed:** for `slash_command`, `api` (host and port) and
  `web.enabled`.
- **`managed_by: git`:** every writing method calls `writable()` first, which
  raises with the managed-in-git message. The web UI also shows a banner and
  disables the forms.

## 4. Workflow engine (`workflows.py`)

### 4.1 Definition

```yaml
id: sev1-security-escalation        # ^[a-z0-9][a-z0-9-]{0,39}$
name: …
enabled: true
once_per_incident: false
triggers: [incident.declared, …]    # any event type, "manual", or "schedule"
schedule: {every_minutes: 30} | {after_minutes: 60, from: declared|updated}
when: {match: all|any|none, rules: [{field: incident.severity, is: [sev1]}]}
steps:
  - action: slack.post_message
    text: "…{{ incident.name }}…"
    continue_on_error: true
```

- **Rule operators:** `is`, `is_not`, `contains_any`, `contains_all`,
  `contains_none`, `is_set`, `gt`, `gte`, `lt`, `lte`.
- **Rule fields:** dotted paths into the context
  (`incident.custom_fields.<slug>`, `event.data.form`, …).
- **Validation:** fields of type, severity and status are checked against the
  config.
- **Template context:** `incident` (the public shape), `event` (`type`,
  `actor`, `data`) and `workflow` (`id`, `name`).

### 4.2 Templates
- Two Jinja `SandboxedEnvironment`s:
  - `SLACK_TEMPLATES` escapes every value inserted into a Slack message. Only
    the `mention`, `mentions`, `channel` and `date` filters can produce Slack
    markup.
  - `PLAIN_TEMPLATES` is for URLs, JSON bodies and API fields.
- Templates are compiled and checked strictly when loaded, so an unknown
  variable or filter is a load error rather than a blank at run time.

### 4.3 Running
- **Selecting workflows:** `on_event(payload)` ignores events whose actor
  starts with `workflow:`, so workflows cannot trigger one another in loops.
  For each enabled workflow whose triggers include the event type, it checks
  the conditions and `once_per_incident`.
- **Queueing (durable):** `repo.enqueue_runs` inserts one `queued` row per
  match, with the workflow definition and template context pinned, and sets
  `events.dispatched_at`, in one transaction. Inserts use `ON CONFLICT DO
  NOTHING` against two unique keys:
  - (`event_id`, `workflow_id`), so an event dispatched twice (normally and by
    the crash sweep) makes one run;
  - `once_key` (`<workflow>:<incident>`), so `once_per_incident` holds even
    for simultaneous events. A run that ends `failed` clears its key.
- **Crash sweep:** `dispatch_pending` re-dispatches events with no
  `dispatched_at` from the last 6 hours. Older ones are marked handled
  without running anything.
- **Claiming:** a worker claims a run with a conditional
  `UPDATE … WHERE status='queued' AND available_at <= now`, setting a lease
  owner token and `lease_until` (5 minutes). Every later write
  (`repo.save_run`) also matches the owner token, so a worker that lost its
  lease cannot overwrite the run.
- **Running steps:** each step is checkpointed as `running` before it acts
  (with an attempt count), then as `succeeded` or `failed`, with
  `next_step` advanced and the lease renewed. Steps run under the actor
  `workflow:<id>`.
  - A failing step stops the run unless it has `continue_on_error`; in that
    case the run ends as `partial`.
  - Each step's detail or error (at most 500 characters) is stored in the run
    log.
- **Retries:** `failure_kind` classifies the error:
  - `refused`: HTTP 429, Slack `ratelimited`, connect timeout;
  - `transient`: 5xx, read timeout, connection errors;
  - `permanent`: everything else.

  `refused` is retried for any action. `transient` is retried only when the
  action is `repeat_safe` (PagerDuty, Opsgenie, invite, set field, assign
  role, attach runbook, or `http.request` with `safe_to_repeat`). There are
  up to `retries` retries (default 2, at most 5), with backoff of 10 s,
  60 s, 300 s (±20%) or `Retry-After`, capped at 15 minutes. The run goes
  back to `queued` with `available_at` set, so no thread waits.
- **Recovery:** `recover` takes runs whose lease expired. If no step was in
  flight, the run is re-queued at `next_step`. If one was, it is repeated
  when the action is safe to repeat; otherwise the step becomes `unknown`
  and the run `needs_attention`, with a note in the timeline and the
  channel. `resolve(run, retry|skip|stop, actor)` records the decision from
  the web UI or the API.
- **Cancelling:**
  - A worker cancels a run (status `cancelled`, `once_key` freed) when its
    workflow is no longer enabled, checked before every step.
  - It also cancels a run that was queued while the incident was open, when
    a retry or resume finds the incident resolved.
  - `cancel_switched_off` (in the maintenance sweep) cancels waiting runs of
    disabled or removed workflows.
  - `cancel(run, actor)` cancels a queued or needs-attention run from the web
    UI or the API.
- **Crash loops:** recovery stops repeating a safe step once it has been
  interrupted on every attempt up to its retry limit, and marks the run
  `needs_attention` instead.
- **Stopping:** `stop()` makes workers hand runs back as `queued` at the
  current step after the step in progress finishes.
- **`once_per_incident`:** satisfied by any earlier run that did not fail.
- **Manual workflows:** queued with `/ir run <id>` or from the web UI.
- **Scheduled workflows:** queued by the scheduler, only while the incident
  is open.
- **Drills:** on a practice incident, steps in `OUTSIDE_ACTIONS`
  (`pagerduty.event`, `opsgenie.alert`, `jira.create_issue`,
  `linear.create_issue`, `http.request`) are recorded as `skipped` and not run.
- **Dry run:** `dry_run` returns each rule's value and result, and each step
  with its templates filled in. Nothing is sent.

### 4.4 Actions

| Action | Required → optional | Behavior |
|---|---|---|
| `slack.post_message` | `text` → `channel` | Defaults to the incident channel |
| `slack.dm` | `users`, `text` | Users as Slack IDs, emails (looked up), `lead` or `role:<slug>` |
| `slack.invite` | → `users`, `groups` | Invites to the incident channel |
| `slack.add_bookmark` | `title`, `url` | |
| `incident.add_note` / `set_field` / `assign_role` / `add_task` | | Go through `IncidentService`, so they are validated and published like any change |
| `incident.request_form` | `form` → `assignee`, `due_in_hours`, `note` | |
| `incident.attach_runbook` | `runbook` | Does nothing (and reports so) if already attached |
| `pagerduty.event` | `routing_key_env` → `summary`, `severity`, `event_action`, `dedup_key`, `source` | Events API v2; the dedup key defaults to the incident identifier |
| `opsgenie.alert` | `api_key_env` → `alert_action`, `message`, `alias`, `priority`, `description`, `responders`, `tags`, `note`, `region` | `GenieKey` auth; US or EU host; acknowledge and close by alias; expects HTTP 202 |
| `jira.create_issue` | `base_url`, `project`, `summary`, `email_env`, `token_env` → … | REST v3 with ADF description; checks the returned key's format before posting it |
| `linear.create_issue` | `api_key_env`, `team_id` (UUID), `title` → … | GraphQL `issueCreate`; `lin_api_` keys sent as is, others as `Bearer`; checks the key and that the URL is on `linear.app` |
| `http.request` | `url` → `connection`, `method`, `headers`, `headers_from_env`, `json`, `body`, `timeout`, `safe_to_repeat` | A fixed https URL, or one under its connection (templates fill the path only); secrets only those the connection lists; no redirects; non-2xx is a failure; 429 and 5xx raise `TransientError` |

- **Secrets:** always named by environment variable (`*_env`) and read when
  the step runs. `workflows check --require-secrets` checks that they are set.
  No step may name `Config.own_secrets()` (the Slack tokens, `DATABASE_URL`,
  `POSTGRES_PASSWORD`, Zoom, the AI key, the SSO and webhook secrets).
- **Connections (`Config.connections`)** are the only way to send a secret:
  - `http.request` with `headers_from_env` must name one that lists them;
  - `jira.create_issue` needs one for any base URL other than
    `https://<site>.atlassian.net`;
  - `Connection.covers(url)` keeps requests under the base URL, with a
    boundary check, so `/api-evil` does not match `/api`.
- **Destinations (`outbound.py`):** the engine's and the webhook
  dispatcher's sessions come from `guarded_session()`.
  - Their connection classes check `sock.getpeername()` right after
    connecting, before TLS or any byte is sent.
  - They refuse any address that is not globally routable (`ipaddress`
    `is_global`, IPv4-mapped forms unwrapped), raising `BlockedDestination`.
  - A connection or webhook with `allow_private_network` uses an unguarded
    session instead.
  - `trust_env` is off, so proxies from the environment are not used.
- **Shared helper:** `_announce_issue` (Jira and Linear) posts the link,
  bookmarks it, and optionally saves the key into a custom field.
- **Status checks:** `_check_status` turns HTTP 429 and 5xx into
  `TransientError` (with `Retry-After`), other failures into `StepError`.
- Every step can also set `retries` (0–5) and `continue_on_error`.

## 5. Feature modules

### 5.1 Runbooks (`runbooks.py`)
- `RunbookDef.applies(inc)` matches on `incident_types` and `severities`.
- **`attach(incident_id, runbook_id, actor)`:**
  1. raises if the runbook is unknown or already attached (the check is
     `runbooks_attached`);
  2. resolves each step's assignee (`lead`, or whoever holds `role:<slug>`
     now);
  3. creates all tasks in one `add_tasks` call, with `due_at = now +
     due_in_minutes`;
  4. adds a timeline entry;
  5. invites the assignees;
  6. posts `messages.runbook_message` (sections, a "Tick off steps" button,
     a "Full runbook" link);
  7. bookmarks the URL and refreshes the kickoff;
  8. publishes `runbook.attached` with the task list.
- **`auto_attach(inc)`** is called from `declare` and from `post_update` when
  the severity changes. It attaches every applicable `auto_attach` runbook
  not yet attached.
- **Other ways in:**
  - `menu_text` and `progress` back `/ir runbook`;
  - the web route `POST /incidents/{id}/runbooks` (role `responder`);
  - the API endpoints in section 6.2.

### 5.2 Metrics (`metrics.py`)
- **Pure functions over an `Inputs` bundle:** incidents, tasks, retros,
  first-update times (`first_timeline_at("update")`), and the IDs of incidents
  that were ever overdue (`incidents_with_event(update_overdue)`).
- **Visibility:** the web layer builds `Inputs` from the incidents the viewer
  may see, so private incidents are filtered before any number is computed.
- **`compute(...)`:**
  - the headline figures;
  - the series, weekly from Monday in the configured timezone for up to 90
    days, monthly beyond;
  - the breakdowns by severity (in config order), by type (by count, with
    unknown types kept), and by runbook.
- **Drills** are left out of every figure and of the CSV.
- **Statistics:** median, and a nearest-rank percentile (90th). Durations are
  in seconds.
- **`incident_rows`** gives one row per incident for the CSV, sorted by
  (`created_at`, `id`).
- **Charts (`web/app.py`):**
  - `metric_chart` lays out single-series bars with 4px rounded tops and
    full-height hover targets, labelling every k-th bar so labels never
    collide;
  - `nice_step` and `duration_chart` pick m, h or d units and tidy ticks;
  - all shapes are emitted as SVG attributes, because the CSP forbids inline
    styles.

### 5.3 Custom fields and forms (`fields.py`, `customforms.py`, `forms.py`)
- `fields.py` validates and converts values for each field type, and builds
  the Block Kit inputs. A field can show only for certain incident types and
  severities.
- `forms.py` builds and parses the declare, update, resolve and roles modals.
- `FormsFlow` (`customforms.py`) opens a named form, saves submissions as
  field changes plus a `form_submissions` row, and handles requests: a DM to
  the assignee, a due time, a reminder, and `form.requested` and
  `form.submitted` events.

### 5.4 Retrospectives (`retros.py`, `retro.py`)
- **States:** offered → collecting → review → complete, or skipped.
- Questions are asked in the channel; answers are stored in
  `retro_responses`.
- The facilitator reviews, turns proposed follow-ups into tasks, and
  completes the retro.
- `retro.py` renders the Markdown document (`/incidents/{id}/retro.md`, and
  the API).

### 5.5 Alerts (`alerts.py`)
- **Intake:** `AlertIntake.receive(source, payload)` renders the source's
  templates (sandboxed) against the alert. The results (name, type, severity,
  lead, dedup key, and whether the alert means resolved) are validated like
  any declaration.
- **What it does with the alert:**
  - declares a new incident;
  - groups the alert into the open incident with the same dedup key;
  - resolves that incident when the alert says so;
  - or ignores the alert.
- **Record:** each alert is stored in `alerts` with the action taken.
- **Slack output:** alert text is escaped before it reaches Slack.

### 5.6 AI assistance (`ai.py`)
- **Disabled unless `ai.enabled`.** The provider is `anthropic` (Anthropic
  API) or `bedrock`.
- **Features:**
  - `catch_up`: a summary for someone joining, shown only to the person who
    asked;
  - `retro_summary`: themes and proposed follow-ups that the facilitator
    edits before any task is created.
- **`Redactor` before sending:**
  - Slack users become `person-N`;
  - emails and IPv4 addresses are replaced with placeholders;
  - recognisable secrets are removed: Slack, GitHub, AWS and `sk-` keys,
    FirstResponder keys, JWTs, private keys, and long base64 strings;
  - placeholders are mapped back only in the text shown in Slack.
- **Limits:** 300 events, 600 characters per item, 60,000 characters in all.
- **Private incidents** are excluded unless `ai.send_private_incidents` is
  set.
- **The model call:** no tools. The output is plain text for people to
  review.

### 5.7 Scheduler (`scheduler.py`)
Runs `tick()` every 30 seconds. It publishes `incident.update_overdue` once
per missed update (when `next_update_at + update_overdue_minutes` has
passed), runs scheduled workflows that are due, and sends retro and form
reminders. Every decision is based on the database (events and workflow
runs), so a restart neither repeats nor skips anything.

### 5.8 First run (`onboarding.py`, `starter/`)
- **Starter packs:** `starter/general` and `starter/security` each hold a
  complete `firstresponder.yaml` and `workflows/`. They have no placeholder
  links or Slack IDs, and no enabled step needs a secret; the tests enforce
  both.
- **`install_starter(pack, path, timezone, invite, docker, force)`** writes a
  pack with `ruamel.yaml`, keeping its comments. It sets the time zone, the
  invitees for every incident type, and `api.host: 0.0.0.0` in Docker. It
  never overwrites a file unless `force` is set, and then only the settings
  file.
- **`run_setup`** runs the wizard:
  - prints the manifest link (`manifest_link`:
    `api.slack.com/apps?new_app=1&manifest_json=…`) and reads the tokens with
    `getpass`;
  - `check_slack` calls `auth.test`, reads the granted scopes from
    `x-oauth-scopes`, and calls `apps.connections.open` with the app token;
  - writes the pack and `.env` (`update_env` keeps other lines, mode 600);
  - creates the first admin with a generated password, linked to the Slack
    user found by email;
  - DMs the welcome text (`welcome_text`).

  `--postgres` writes `config/postgres.env` (the database password only) and
  `DATABASE_URL`, and defers the admin to after the first start. Slack and
  the database are injected (`client_factory`, `repo_factory`), so the tests
  run offline.
- **`run_doctor`** reports one OK, WARN or FAIL line each for: settings,
  workflows and strict templates, required secrets (`required_secrets`),
  Slack tokens and scopes, the database revision against the migration head
  (read only), web UI accounts, SSO and `public_url`, and `api.host`. It
  exits 1 on any FAIL.

- **Browser setup (`web/setup_wizard.py`):** `cmd_run` calls `serve_setup`
  when the Slack tokens are missing.
  - It serves a separate small FastAPI app on the settings' address (or
    127.0.0.1:8080, or the next free port; 0.0.0.0 in Docker), with the same
    CSP.
  - The one-time setup code is printed on start; ten wrong codes lock the
    page until a restart. A correct code sets a `SameSite=Strict` session
    cookie, and every POST carries a CSRF token.
  - Steps: Slack (`check_slack`), then your login (password rules from
    `web/auth.py`, and the browser's time zone in a hidden field).
  - Finishing calls `install_starter("general", ...)`, `write_secrets` and
    `create_admin`, then stops the setup server. `cmd_run` loads the new
    `.env` and starts as usual on the same port.
  - An existing settings file is kept.
- **Getting started checklist** (`onboarding.getting_started`, shown by
  `web/app.py` to admins):
  - items: Slack, practice incident, `#incidents`, incident types, who
    responds, paging, teammates;
  - each one is done when the data says so: a drill exists,
    `announce_channel` is set, any `invite_users`, an enabled paging step,
    more than one user or SSO;
  - incident types are "reviewed" via an `app_state` flag (`app_state` is
    migration 0012), set by the **Looks good** button or by saving a type.
- **Checklist actions** (`/getting-started/*`, admin, CSRF):
  - `practice` declares `practice_declaration()` with the chosen lead, and
    can link the user's `slack_user_id` and send `welcome_text`;
  - `announce` creates a public `incidents` channel (falling back to
    alternatives if the name is taken) and saves `announce_channel`;
  - `security-template` replaces the settings with `starter_text("security")`
    through `SettingsStore` (validated, with history) and adds its workflows,
    only while no settings revision or real incident exists;
  - `dismiss` hides the checklist.
- **People pickers** use `onboarding.slack_members` (`users.list`, skipping
  bots and deactivated accounts), cached for ten minutes.

### 5.9 Webhooks (`webhooks.py`)
- **Sending:** the dispatcher sends due `pending` deliveries as a POST of the
  event JSON.
- **Headers:** `X-FirstResponder-Event`, `-Delivery`, `-Timestamp`, and
  `-Signature: v1=<hex HMAC-SHA256(secret, "v1:<ts>:<body>")>`.
- **Success:** any 2xx counts as delivered.
- **Retries:** after 30 s, 2 m, 10 m, 1 h and 6 h, then the delivery is
  marked `failed`.
- **Restarts:** the queue is in the database, so a restart loses nothing.

## 6. Interfaces

### 6.1 Slack (`slack_app.py`, `commands.py`, `messages.py`)

**Handlers:**
- the slash command (default `/ir`);
- buttons matching `^fr_btn_` (kickoff and update buttons);
- `^fr_retro_` (retrospective);
- `fr_form_open`;
- one `view` handler per modal callback.

**Subcommands** (`commands.dispatch`):

| Subcommands | Where |
|---|---|
| `new` (or `declare`), `drill`, `help` | anywhere |
| `update`, `resolve`, `roles`, `lead`, `note`, `timeline`, `tasks`, `task`, `form`, `runbook`, `run`, `summary`, `retro` | in an incident channel |

**Messages:**
- `messages.py` builds all Block Kit messages: kickoff, update, resolve,
  runbook, task list and help.
- User text is escaped with `messages.escape`.
- Long text is clipped to Slack's limits.

### 6.2 REST API (`api.py`)

Authentication is `Authorization: Bearer fr_…`.
- **Read endpoints** accept any key.
- **Write endpoints** need `can_write`.
- **Private incidents** are visible only to `can_read_private` keys.
- Every call is audited.
- **OpenAPI docs** are at `/docs` when the API is enabled.

| Method and path | Access |
|---|---|
| `GET /healthz` | none |
| `GET /api/v1/config` | read |
| `GET /api/v1/incidents`, `/incidents/{id}`, `/incidents/{id}/timeline` | read |
| `GET /api/v1/events` (paging with `before_id`), `/workflows`, `/workflow_runs` | read |
| `GET /api/v1/incidents/{id}/tasks`, `/api/v1/tasks` | read |
| `GET /api/v1/incidents/{id}/retrospective` (Markdown) | read |
| `GET /api/v1/incidents/{id}/forms`, `/incidents/{id}/runbooks` | read |
| `GET /api/v1/metrics?days=30\|90\|180\|365&type=&severity=` | read (422 for any other `days`) |
| `POST /api/v1/incidents` | write |
| `POST /api/v1/incidents/{id}/updates`, `/notes`, `/roles`, `/tasks`, `/resolve` | write |
| `PATCH /api/v1/tasks/{id}` | write |
| `POST /api/v1/incidents/{id}/forms/{form}` | write |
| `POST /api/v1/incidents/{id}/runbooks/{runbook}` | write (404 unknown, 409 already attached) |
| `POST /api/v1/alerts/{source}` | write (202) |
| `GET /api/v1/workflow_runs/{id}` | read |
| `POST /api/v1/workflow_runs/{id}/resolve` (`retry`, `skip` or `stop`) | write (409 if the run is not waiting) |
| `POST /api/v1/workflow_runs/{id}/cancel` | write (409 unless the run is queued or needs attention) |

`POST /api/v1/incidents` accepts `"drill": true`, and incident objects carry
`"drill"`.

### 6.3 Web UI (`web/app.py`, `web/auth.py`, `sso.py`, templates)

- **Pages:**
  - `@page(path, role)` checks the session and the role:
    `viewer` < `responder` < `admin`;
  - every page needs a signed-in user;
  - `/settings/*` needs `admin`.
- **Sessions:**
  - a random token in an HttpOnly cookie; only its SHA-256 hash is stored;
  - 12 hours by default (`web.session_hours`);
  - each session has its own CSRF token, which every POST form must send
    back (compared with `hmac.compare_digest`; a mismatch is audited as
    `denied`).
- **Passwords:** scrypt (n=2^14, r=8, p=1, 32 bytes). After 5 failed
  sign-ins within 15 minutes, that account name is locked from that address.
- **SSO (`sso.py`):** OIDC authorization code flow.
  - PKCE (S256), a `state` bound to the browser by a cookie, and a `nonce`.
  - The ID token's signature is verified with PyJWT against the provider's
    JWKS (`jwks_uri` from discovery, cached an hour; an unknown `kid`
    triggers a refetch at most once a minute, for key rotation). Only
    asymmetric algorithms the provider advertises are accepted.
  - Issuer, audience (and `azp`), expiry, `iat`, `nbf` and nonce are then
    checked.
  - Only verified emails are accepted.
  - Users are matched by `issuer|sub` only. On first sign-in, an account is
    created with `sso.default_role`, or `admin` if the email is listed in
    `sso.admins`.
- **Response headers:**
  - `Content-Security-Policy: default-src 'self'; img-src 'self' data:;
    style-src 'self'; script-src 'self'; frame-ancestors 'none';
    form-action 'self'; base-uri 'none'`;
  - `Cache-Control: no-store`.
- **Front end:** no inline scripts or styles anywhere; there is a bundled
  font and no CDN.
- **CSV exports** (metrics, audit) pass every cell through `csv_safe`, which
  prefixes values starting with `= + - @` with `'`.
- **Pages:**
  - `/` dashboard;
  - `/incidents` (with filters);
  - `/incidents/{id}` with tabs for overview, timeline, tasks, forms,
    runbooks and retro;
  - `/tasks`, `/runs` (with retry, skip and stop for runs that need
    attention, role `responder`), `/metrics`, `/metrics.csv`, `/account`;
  - `/settings/{general, catalog, types, fields, workflows, webhooks,
    apikeys, users, alerts, audit, yaml, history}`.

## 7. Command line (`__main__.py`)

```
python -m firstresponder setup [--pack general|security] [--yes] [--postgres] [--force] ...
python -m firstresponder doctor
python -m firstresponder [run]
python -m firstresponder migrate
python -m firstresponder apikey create NAME [--write] [--private] | list | revoke NAME
python -m firstresponder workflows check [--require-secrets] [--no-strict]
python -m firstresponder workflows test [PATH ...]
python -m firstresponder workflows impact --base BASE_CONFIG [--tests PATH ...]
python -m firstresponder workflows dry-run WORKFLOW_ID --incident N [--trigger EVENT]
python -m firstresponder user create NAME [--role admin|responder|viewer] [--generate]
python -m firstresponder user list | passwd NAME [--generate] | disable NAME | enable NAME
```

**Workflow tests (`wftest.py`):**
- `workflows test` loads scenario files. Each gives an incident, a trigger
  and event data, and the workflows expected to run or not run, with step
  expectations.
- It evaluates them through the engine with fakes; nothing is sent.
- `workflows impact` compares two checkouts and writes a Markdown report of
  the workflows added, removed or changed, and the scenarios whose outcome
  changed. The CI pipelines post it on pull requests.

## 8. Deployment and config as code

- **Container:**
  - The `Dockerfile` runs as uid 1000, with `/config` (settings, workflows,
    `.env`) and `/data` (SQLite). It sets `FIRSTRESPONDER_IN_DOCKER=1`.
  - `docker-compose.yml` uses SQLite in a volume; `docker-compose.postgres.yml`
    adds Postgres. A `.env` next to the compose file is passed in if present.
  - `.dockerignore` keeps secrets and data out of builds.
- **`examples/config-as-code/`:**
  - **GitHub Actions:** validate, test, impact comment; deploy over SSH, or
    to ECS via OIDC with staging then production.
  - **GitLab CI (`gitlab-ci.yml`):**
    - the same checks;
    - `ci/post_impact_note.py` posts or updates a single merge request note,
      found by a hidden marker;
    - `ci/render_task_definition.py` swaps the image into the ECS task
      definition and drops read-only fields;
    - deploys run one at a time, and production is a manual job.
  - **Supporting files:** the ECS task definition, IAM trust policies,
    CODEOWNERS and a merge request template.
- **Template repository:** `sameer448/firstresponder-config` (private)
  packages the same setup for an organization to copy.

## 9. Tests

- 293 tests in `tests/`, run with `python -m unittest` from the repo root.
- **CI (`.github/workflows/ci.yml`):**
  - the tests;
  - `tests/test_postgres.py` against a `postgres:17` service (skipped
    locally unless `FIRSTRESPONDER_TEST_POSTGRES_URL` is set);
  - Docker image checks;
  - on `v*` tags, a multi-arch image published to
    `ghcr.io/<owner>/firstresponder`.
- **Fakes (`tests/fakes.py`):**
  - Slack client: records every call and can be told to fail;
  - HTTP session for the outbound actions;
  - clock;
  - AI client.
  Local HTTP servers stand in for GitLab in `test_ci_scripts.py`. Nothing
  touches the network.
- **Main suites:**
  - `test_service`: lifecycle;
  - `test_workflows`: engine and actions;
  - `test_wftest`: scenario tests and impact;
  - `test_web`, `test_api`;
  - `test_enterprise`: SSO, audit, private incidents, alerts, PagerDuty and
    Jira;
  - `test_retros_ai`: retros and redaction;
  - `test_customforms`, `test_managed_by`;
  - `test_metrics_runbooks`: metrics, runbooks, Opsgenie, Linear, CSV safety;
  - `test_durable_runs`: queueing, retries, recovery, fencing, decisions, the
    migration;
  - `test_onboarding`: starter packs, setup, doctor, drills;
  - `test_outbound`: addresses, connections, the connect-time guard with a
    real local server, webhooks;
  - `test_postgres`: the durable-run guarantees on PostgreSQL.
- Tests that call `main()` must patch `load_dotenv` and set
  `FIRSTRESPONDER_CONFIG` and `DATABASE_URL` to a temporary folder; otherwise
  they read a real `.env` and start a real bot.

## 10. Behaviors worth knowing when changing the code

- **The incident change and its event are still two transactions.** The
  event, its webhook deliveries and its workflow runs are durable together
  (with the crash sweep). But a crash between saving an incident change and
  storing its event loses that event. Closing this needs the unit-of-work
  refactor (spec REL-01).
- **A run picked up after a crash waits for its lease to expire** (up to 5
  minutes) before another worker takes it.
- **Effects outside FirstResponder are at least once only for actions that
  are safe to repeat;** everything else stops for a person rather than risk a
  duplicate.
- **Workflow changes never trigger workflows.** Actor `workflow:<id>` stops
  loops, but it also means one workflow cannot deliberately chain into
  another.
- **SQLite and concurrency.** Four workflow threads, the scheduler, the
  dispatcher and the web server all share one SQLite file. Writes are short,
  but heavy use should move to PostgreSQL.
- **Redaction gaps.** IPv6 addresses are not replaced, and other personal
  data (phone numbers, names typed as plain text) is not detected.
- **Metrics load everything visible into memory:** see the review's open
  points.
