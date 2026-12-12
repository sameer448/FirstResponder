# FirstResponder

Open-source, Slack-native incident management. Declare an incident with one
command and get a ready-to-work private channel. Then run the whole incident
from Slack: updates, roles, tasks, timeline and resolution. A web UI shows
every incident, drafts the retrospective and manages the settings, custom
fields and workflows.

```
/ir security
  └─ form: name · summary · type · severity · current status · next steps · next update
       └─ FirstResponder
            • creates a PRIVATE channel   #ir-2026-12-02-security-phishing-of-finance-team
            • invites the declarer plus the people and groups mapped to the incident type
            • creates a Zoom bridge (optional)
            • bookmarks the IR plan, the type's playbook and the bridge
            • posts and pins the incident card: severity, status, people, summary, next steps
            • sets the channel topic (🔴 SEV1 · 🔍 Investigating · IR-12) and keeps it current
            • schedules a reminder before the next update is due
            • optionally tells an announcement channel (identifier, type and severity only)
```

Apache-2.0 licensed.

## Commands

| Command | Where | What it does |
|---|---|---|
| `/ir` or `/ir <type>` | anywhere | Opens the declare form. `/ir cybersecurity incident` preselects Security. |
| `/ir update` | incident channel | Posts a status update: status, severity, current status, next steps, next update. Moves the reminder. |
| `/ir lead [@person]` | incident channel | Takes the lead yourself, or hands it to someone (they are added to the channel). |
| `/ir roles` | incident channel | Assigns roles: Incident Lead, Communications Lead, Technical Lead, Scribe (configurable). Assignees are added to the channel. |
| `/ir task <text> [@person]` | incident channel | Adds a follow-up task, optionally with an owner. |
| `/ir tasks` | incident channel | Opens the task list: tick tasks off, add new ones with an owner and due date. |
| `/ir note <text>` | incident channel | Adds a note to the timeline. |
| `/ir timeline` | incident channel | Shows the timeline (only you see it). |
| `/ir resolve` | incident channel | Resolves the incident, records the resolution and duration, cancels the reminder. |
| `/ir run [workflow]` | incident channel | Lists the manual workflows, or runs one on this incident. |
| `/ir help` | anywhere | Lists the commands. |

### The incident channel

The **incident card** pinned at the top of the channel is edited in place
after every update, role change and task change, so it always shows the
current state:

```
🔴 IR-12: Phishing of finance team
🔴 SEV1 - Critical · 🔍 Investigating · 🏷 Security · Declared today at 2:04 PM by @sam
Incident Lead @sam        Communications Lead @alex
Technical Lead @jo        Next update today at 3:00 PM
──────────────
📝 Summary          📍 Current status          ▶️ Next steps
──────────────
Affected systems: Email, VPN      Attack vector: Phishing
☑️ Tasks 2/5 done · 📣 3 updates
[📣 Post update] [👥 Roles] [☑️ Tasks] [📝 Note] [🎥 Join bridge] [✅ Resolve] [⋯ Timeline, Open in web UI]
```

Updates show what changed as `~before~ → after`. The channel topic shows
severity and status, and changes only when they do (Slack posts a line each
time the topic changes). Reminders come with a **Post update** button. When
the incident is resolved, the card loses its buttons, and a summary is posted
with the time to resolve, the number of updates and any tasks still open.

Severity and status emoji are configurable (`emoji: ":fire:"` on any
severity or status); severities without one get 🔴 🟠 🟡 🔵 ⚪ by position.

### Follow-up tasks

Tasks are the action items of an incident: `/ir task Rotate the leaked key @alex`,
the **Tasks** button, a workflow step (`incident.add_task`), the web UI or the
API. Owners are added to the channel. Tasks can still be added and ticked off
after the incident is resolved, and every open task shows on the web UI's
**Tasks** page.

## Quick start (a test workspace on your own computer)

FirstResponder uses Slack **Socket Mode**: it connects out to Slack, so it
needs no public URL, tunnel or open port.

1. **Create the Slack app.** At api.slack.com/apps choose **Create New App →
   From a manifest**, pick your workspace and paste `slack_manifest.yaml`.
   Then:
   - **Basic Information → App-Level Tokens → Generate**, with the
     `connections:write` scope. This is `SLACK_APP_TOKEN` (`xapp-…`).
   - **Install App → Install to Workspace.** The Bot User OAuth Token is
     `SLACK_BOT_TOKEN` (`xoxb-…`).
2. **Configure.**
   ```
   copy .env.example .env                              # paste the two tokens
   copy firstresponder.example.yaml firstresponder.yaml
   ```
   In `firstresponder.yaml`, set the people to invite for each incident type
   (Slack user IDs or emails) and your playbook links. To find someone's
   Slack user ID, open their profile, then **⋮ → Copy member ID**.
3. **Run.**
   ```
   py -3.12 -m venv .venv
   .venv\Scripts\python -m pip install -r requirements.txt
   .venv\Scripts\python -m firstresponder
   ```
4. In Slack, type `/ir security`.

Incident data is stored in SQLite (`firstresponder.db`) by default.

5. **Optional: the web UI.** In `firstresponder.yaml` set `web: {enabled: true}`,
   create your account and restart:
   ```
   .venv\Scripts\python -m firstresponder user create admin --role admin
   ```
   Then open http://127.0.0.1:8080 and sign in.

## Web UI

The web UI runs inside the same process as the bot (no extra service), on
`api.host`:`api.port` (default `127.0.0.1:8080`).

| Page | What it shows |
|---|---|
| Dashboard | Open incidents by severity, overdue updates, incidents and mean time to resolve over 30 days, open tasks |
| Incidents | Search and filter every incident; each one has an overview, tasks, the timeline, workflow runs and a **retrospective** draft (Markdown, ready for your wiki) |
| Tasks | Every follow-up across incidents; tick them off here or in Slack |
| Workflow runs | Each run with the result of every step |
| Settings | General settings, severities / statuses / roles, incident types (who to invite, playbooks), custom fields (with conditions), workflows (YAML editor with check and dry run), webhooks, API keys, users, the raw YAML, and the change history |

**Settings stay in `firstresponder.yaml`.** You can keep editing the file by
hand or keep it in git. Every save from the web UI:
- is checked in full first (the config, and that every workflow still loads
  with it); a bad change is refused and nothing changes;
- keeps the comments in your file;
- applies at once, without a restart (only the slash command, the web
  address, and turning the web UI or API on or off need one);
- is recorded in **History** with who made it and the full text, so any
  earlier version can be restored in one click.

**Accounts.** Three roles: `viewer` (read), `responder` (add notes and tasks),
`admin` (everything, including settings, API keys and users). Manage them in
**Settings → Users** or from the command line:

```
python -m firstresponder user create alex --role responder   # asks for a password
python -m firstresponder user create ops --role viewer --generate
python -m firstresponder user list
python -m firstresponder user passwd alex
python -m firstresponder user disable alex
```

Passwords are hashed with scrypt; sessions are server-side, expire after
`web.session_hours` (default 12), and every form carries a CSRF token. Five
failed sign-ins lock that user name from that address for 15 minutes. Pages
are served with a strict Content-Security-Policy and load nothing from the
internet. Set `web.public_url` (e.g. `https://firstresponder.example.com`) to
get **Open in web UI** links in Slack; keep `api.host: 127.0.0.1` and put a
reverse proxy with TLS in front if people reach it from other machines.

## Custom fields

Define your own fields in `firstresponder.yaml`. FirstResponder adds them to
the Slack forms, shows them on the pinned message, and includes them in the
API, webhooks and timeline.

```yaml
custom_fields:
  - slug: attack_vector             # used in the API and webhooks; never change it once in use
    name: Attack vector             # what people see
    type: select
    options: [Phishing, Malware, Insider, Unknown]
    forms: [declare, update]        # declare | update | resolve (default: declare, update)
    required: [declare]             # true = required everywhere it appears
    show_when:                      # optional: only for these types / severities
      incident_types: [security, phishing]
      severities: [sev1, sev2]
    description: Best guess is fine # hint under the field
    show_on_pinned_message: true    # default true
```

| Type | Slack control | Stored as |
|---|---|---|
| `text`, `textarea` | Text box (one line / several) | text |
| `number` | Number box | number |
| `checkbox` | Yes tick box | true / false |
| `date`, `datetime` | Date / date-and-time picker | `2026-12-02` / `2026-12-02T15:00:00Z` |
| `select`, `multi_select` | Dropdown (one / several) | option text / list |
| `user`, `multi_user` | People picker (one / several) | Slack user ID(s) |

- **Conditional fields.** A field with `show_when` appears only for those
  incident types or severities. When a responder changes the type or
  severity on an open form, the form redraws and keeps what was already
  typed. A hidden field is never required, and any value left in it is
  discarded.
- **Dynamic fields.** `show_when.fields` makes a field depend on the answer
  to another field. Changing that answer redraws the form at once:

  ```yaml
    - slug: phishing_sender
      name: Phishing sender address
      type: text
      required: [declare]                      # required only when it is showing
      show_when:
        fields: {attack_vector: Phishing}      # or a list: [Phishing, Malware]
    - slug: customers_affected
      name: Customers affected
      type: number
      show_when:
        fields: {customer_impact: true}        # a checkbox: true or false
  ```

  Rules: the deciding field must be a `select`, `multi_select` (any chosen
  option counts) or `checkbox`, and it must be defined **above** the
  dependent field, so conditions can never loop. Conditions can be chained
  (C depends on B, which depends on A) and combined with `incident_types`
  and `severities`; all must hold. If a condition stops holding later, for
  example after the severity drops, the stored value is kept but no longer
  shown.
- **Updates.** The update form starts with the current values. Changes are
  listed in the update message (`Users affected: 12 → 40`) and published as
  `incident.custom_field_changed` events.
- **Resolve form.** Fields can be required here only, e.g. a root cause.
- **API.** `GET /api/v1/config` lists the field definitions. Declare, update
  and resolve accept `"custom_fields": {"slug": value}`. On update, `null`
  clears a field and fields you leave out keep their values.

Option text is stored as typed, so renaming an option does not change
incidents that already have the old text.

## Workflows

Workflows automate the response: *when this happens, and these conditions
hold, do these steps.* Each workflow is a YAML file in the `workflows/`
folder next to `firstresponder.yaml` (change it with `workflows_dir`).
Copy one from [`examples/workflows/`](examples/workflows) to start.

```yaml
id: sev1-security-escalation            # unique: lowercase letters, numbers, hyphens
name: Escalate SEV1 security incidents
enabled: true                           # default true
once_per_incident: false                # true: at most once per incident
triggers: [incident.declared, incident.severity_changed]
when:
  match: all                            # all | any | none
  rules:
    - {field: incident.type, is: security}
    - {field: incident.severity, is: sev1}
    - {field: incident.custom_fields.affected_systems, contains_any: [Customer data]}
steps:
  - action: slack.invite
    users: [U0123CISO]
  - action: slack.post_message
    text: ":rotating_light: SEV1. {{ incident.lead | mention }} is leading."
  - action: http.request
    url: https://pager.example.com/v1/events
    headers_from_env: {Authorization: PAGER_TOKEN}
    json: {summary: "{{ incident.identifier }} {{ incident.name }}"}
    continue_on_error: true
```

**Triggers.** Any event type (see *Events and webhooks* below), or `manual`
for workflows people run with `/ir run <id>` in the incident channel.
`/ir run` on its own lists them. `incident.declared` fires once the channel,
invites, bridge and kickoff message are in place.

**Conditions.** `field` is a path into the incident or the event, for example:

- `incident.type`, `incident.severity`, `incident.status` (compared by slug)
- `incident.custom_fields.<slug>`
- `incident.lead`
- `event.data.from` and `event.data.to` (on `*_changed` events)
- `event.data.field` (on `incident.custom_field_changed`)

| Operator | Meaning |
|---|---|
| `is`, `is_not` | Equals the value, or one of a list of values |
| `contains_any`, `contains_all`, `contains_none` | For lists, e.g. multiple-choice fields |
| `is_set` | `true` if it has a value, `false` if empty |
| `gt`, `gte`, `lt`, `lte` | Number comparisons |

**Actions.**

| Action | Settings |
|---|---|
| `slack.post_message` | `text`; `channel` (default `incident`, or a channel ID) |
| `slack.dm` | `users` (Slack IDs or emails), `text` |
| `slack.invite` | `users` and/or `groups`: add people to the incident channel |
| `slack.add_bookmark` | `title`, `url` |
| `incident.add_note` | `text`: add a timeline note |
| `incident.set_field` | `field` (custom field slug), `value` |
| `incident.assign_role` | `role` (`lead` or a role slug), `user` |
| `incident.add_task` | `title`; `assignee` (a Slack user ID, e.g. `"{{ incident.lead }}"`), `due_in_hours` |
| `http.request` | `url`; `method` (default POST), `json` or `body`, `headers`, `headers_from_env`, `timeout` (seconds) |

Every step can have a `name` and `continue_on_error: true`. Otherwise the
first failing step stops the run.

**Templates.** Text settings can include `{{ ... }}`. The variables are
`incident` (the same fields as the API), `event` (`type`, `actor`, `data`)
and `workflow` (`id`, `name`). Filters:

- `mention` turns a user ID into an @mention, and `mentions` does the same for a list.
- `channel` links a channel.
- `date` shows a time in each reader's own time zone.
- Jinja's built-in filters also work, such as `join` and `default`.

In Slack messages, every inserted value is escaped, so an incident name can
never become an `@channel` ping or a disguised link. Templates run in
Jinja's sandbox.

**Secrets.** Never put a secret in a workflow file. `headers_from_env` reads
a header's value from an environment variable, which you set in `.env`.
`http.request` only calls `https://` URLs (plain `http` is allowed for
localhost) and never follows redirects.

**Safety.** Anything a workflow does is attributed to `workflow:<id>` on the
timeline. Events caused by a workflow never trigger workflows, so workflows
cannot set each other off in a loop.

**Checking and testing.**

```
python -m firstresponder workflows check                     # validate every file and list them
python -m firstresponder workflows dry-run sev1-security-escalation --incident 4
```

FirstResponder checks every workflow at startup and refuses to start if one
is wrong. The error names the file, the workflow and the step.

`dry-run` shows whether each rule holds and every step with its templates
filled in, without doing anything.

Each run is recorded with a log of its steps. List the runs with
`GET /api/v1/workflow_runs?incident_id=4`. A run's status is `succeeded`,
`partial` (a step marked `continue_on_error` failed) or `failed`.

## REST API

Turn it on in `firstresponder.yaml` (`api: {enabled: true}`), restart, and create a key:

```
python -m firstresponder apikey create siem            # read-only
python -m firstresponder apikey create soar --write    # can declare and change incidents
python -m firstresponder apikey list
python -m firstresponder apikey revoke siem
```

Keys are shown once and stored only as a hash. Send them as
`Authorization: Bearer fr_...`. Interactive docs are at `http://127.0.0.1:8080/docs`.

| Method and path | Key | What it does |
|---|---|---|
| `GET /api/v1/config` | read | Incident types, severities, statuses and roles |
| `GET /api/v1/incidents?state=open\|resolved\|all&limit=&before_id=` | read | Newest first, paged |
| `GET /api/v1/incidents/{id}` | read | One incident |
| `GET /api/v1/incidents/{id}/timeline` | read | Its timeline |
| `GET /api/v1/events?after=&incident_id=` | read | The event log, for polling consumers |
| `GET /api/v1/workflows` | read | Loaded workflows |
| `GET /api/v1/workflow_runs?incident_id=&workflow_id=` | read | Workflow runs with their step logs |
| `POST /api/v1/incidents` | write | Declare (needs `lead`, a Slack user ID). The channel is set up exactly as from Slack |
| `POST /api/v1/incidents/{id}/updates` | write | Post an update; fields you leave out keep their values |
| `POST /api/v1/incidents/{id}/notes` | write | Add a timeline note |
| `POST /api/v1/incidents/{id}/roles` | write | Assign roles, e.g. `{"lead": "U…", "roles": {"comms": "U…"}}` |
| `POST /api/v1/incidents/{id}/resolve` | write | Resolve |
| `GET /api/v1/incidents/{id}/tasks` · `GET /api/v1/tasks?state=open\|done\|all&assignee=` | read | Tasks |
| `POST /api/v1/incidents/{id}/tasks` | write | Add a task: `{"title": "…", "assignee": "U…", "due_at": "…"}` |
| `PATCH /api/v1/tasks/{id}` | write | `{"done": true}` or `false` |
| `GET /api/v1/incidents/{id}/retrospective` | read | The retrospective draft as Markdown |

Actions taken through the API show up in Slack and on the timeline as the
key's name (e.g. `api:soar`).

## Events and webhooks

Every change to an incident is recorded as an event:

`incident.declared` · `incident.channel_created` · `incident.updated` ·
`incident.status_changed` · `incident.severity_changed` · `incident.lead_changed` ·
`incident.roles_changed` · `incident.note_added` · `incident.custom_field_changed` ·
`incident.resolved` · `task.created` · `task.completed` · `task.reopened`

Webhooks listed in `firstresponder.yaml` receive these events as JSON POSTs:

```json
{"id": 12, "type": "incident.severity_changed", "occurred_at": "2026-12-02T15:05:00Z",
 "actor": "U0123ABCD", "data": {"from": "sev2", "to": "sev1"}, "incident": {"identifier": "IR-4", "...": "..."}}
```

Headers: `X-FirstResponder-Event`, `X-FirstResponder-Delivery` (use it to
de-duplicate), `X-FirstResponder-Timestamp` and `X-FirstResponder-Signature`,
which is `v1=` + hex HMAC-SHA256 of `v1:<timestamp>:<raw body>` keyed with
your secret. Reject requests whose timestamp is more than 5 minutes old.

Any 2xx response counts as delivered. Anything else is retried after 30 s,
2 min, 10 min, 1 h and 6 h. Deliveries are queued in the database, so a
restart loses nothing.

## Production

Put `firstresponder.yaml` and your `workflows/` folder in a `config/`
folder (the web UI saves changes there, so it is mounted writable). Copy
`.env.example` to `.env`, add `POSTGRES_PASSWORD`, then run
`docker compose up -d`. This starts FirstResponder and Postgres. Run exactly
**one** FirstResponder instance. For the web UI inside Docker, set
`api.host: 0.0.0.0` in the config; compose publishes it on `127.0.0.1:8080`
of the host only.

## Configuration notes
- **Slack user groups** (`invite_groups`) need a paid Slack plan. On the free
  plan, use `invite_users`.
- **Zoom**: create a Server-to-Server OAuth app with the `meeting:write:meeting`
  scope, set `zoom.enabled: true`, and fill in the `ZOOM_*` variables. The
  default meeting topic is `Incident bridge IR-12`, which keeps incident names
  out of Zoom.
- **Channel privacy**: incident channels are private unless you set
  `channel.private: false`.
- **Announcements**: `announce_channel` takes a channel ID. That channel
  never sees the incident name or summary.

## Safety
- Text typed by responders is escaped, so it can never become an `@channel`
  ping or a disguised link.
- Every incident channel is created by FirstResponder's own bot, so a private
  channel really is private.
- The bot only invites the people configured for the incident type, plus the
  declarer and anyone handed the lead. It never pages or messages anyone else.
- When a setup step fails (an invite, a bookmark, Zoom), the failure is posted
  in the channel as a setup note and the rest of the setup still runs.

## Roadmap
- [x] Declare, private channel, invites by type, bookmarks, Zoom, kickoff, reminders
- [x] Updates, roles, notes, timeline, resolve; buttons on the pinned message
- [x] Phase 1: event log, signed webhooks, REST API with keys, database migrations
- [x] Phase 2: custom fields and forms (10 field types, required and conditional fields)
- [x] Phase 3: workflows as YAML (triggers, conditions, 8 actions, templates, run log, dry-run)
- [x] Phase 4: web UI (dashboard, incidents, tasks, retrospectives, settings editor, users), follow-up tasks, redesigned Slack messages and channel topic
- [ ] Next: scheduled workflows (e.g. every 30 minutes while open), Jira / PagerDuty / email actions, Sign in with Slack, status page, metrics over time

## Development
```
.venv\Scripts\python -m unittest discover -s tests -t .
```
The tests use fakes for Slack and Zoom and never touch the network.

Schema changes need a migration in `firstresponder/migrations/versions/`.
Copy the newest file, bump `revision` and `down_revision`, and write the
`upgrade()` steps. `tests/test_platform.py` fails if the migrations and the
models in `db.py` disagree. Migrations run automatically on start.
