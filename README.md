# FirstResponder

Open-source, Slack-native incident management. Declare an incident with one
command and get a ready-to-work private channel. Then run the whole incident
from Slack: updates, lead handover, timeline and resolution.

```
/ir security
  └─ form: name · summary · type · severity · current status · next steps · next update
       └─ FirstResponder
            • creates a PRIVATE channel   #ir-2026-12-02-security-phishing-of-finance-team
            • invites the declarer plus the people and groups mapped to the incident type
            • creates a Zoom bridge (optional)
            • bookmarks the IR plan, the type's playbook and the bridge
            • posts and pins the kickoff: summary, current status, next steps, next update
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
| `/ir note <text>` | incident channel | Adds a note to the timeline. |
| `/ir timeline` | incident channel | Shows the timeline (only you see it). |
| `/ir resolve` | incident channel | Resolves the incident, records the resolution and duration, cancels the reminder. |
| `/ir help` | anywhere | Lists the commands. |

The pinned message at the top of every incident channel has buttons for
**Post update**, **Assign roles**, **Add note**, **Timeline** and **Resolve**.
The message is edited in place after every update and role change, so it
always shows the current status, severity, roles and next steps. When the
incident is resolved, the buttons are removed and the message shows how long
the incident took.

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
| `POST /api/v1/incidents` | write | Declare (needs `lead`, a Slack user ID). The channel is set up exactly as from Slack |
| `POST /api/v1/incidents/{id}/updates` | write | Post an update; fields you leave out keep their values |
| `POST /api/v1/incidents/{id}/notes` | write | Add a timeline note |
| `POST /api/v1/incidents/{id}/roles` | write | Assign roles, e.g. `{"lead": "U…", "roles": {"comms": "U…"}}` |
| `POST /api/v1/incidents/{id}/resolve` | write | Resolve |

Actions taken through the API show up in Slack and on the timeline as the
key's name (e.g. `api:soar`).

## Events and webhooks

Every change to an incident is recorded as an event:

`incident.declared` · `incident.channel_created` · `incident.updated` ·
`incident.status_changed` · `incident.severity_changed` · `incident.lead_changed` ·
`incident.roles_changed` · `incident.note_added` · `incident.custom_field_changed` ·
`incident.resolved`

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

Copy `.env.example` to `.env`, add `POSTGRES_PASSWORD`, then run
`docker compose up -d`. This starts FirstResponder and Postgres. Run exactly
**one** FirstResponder instance.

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
- [ ] Phase 3: workflows as YAML (triggers, conditions, actions)
- [ ] Workflow rules (on declare or severity change: page, post, create a ticket)
- [ ] Postmortem draft from the timeline, follow-up action items
- [ ] Web dashboard, metrics (time to resolve), REST API and webhooks
- [ ] Integrations: PagerDuty/Opsgenie, Jira/Linear, status page, Google Meet

## Development
```
.venv\Scripts\python -m unittest discover -s tests -t .
```
The tests use fakes for Slack and Zoom and never touch the network.

Schema changes need a migration in `firstresponder/migrations/versions/`.
Copy the newest file, bump `revision` and `down_revision`, and write the
`upgrade()` steps. `tests/test_platform.py` fails if the migrations and the
models in `db.py` disagree. Migrations run automatically on start.
