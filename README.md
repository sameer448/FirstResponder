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

## Documentation

| Document | For |
|---|---|
| This README | Installing, using and configuring FirstResponder |
| [CHANGELOG.md](CHANGELOG.md) | What changed in each version, and upgrade notes |
| [docs/config-as-code.md](docs/config-as-code.md) | Managing settings and workflows in git, with CI/CD |
| [docs/architecture.md](docs/architecture.md) | How it works inside, for people changing the code |
| [docs/implementation-review.md](docs/implementation-review.md) | What is verified, and the open points |
| [SECURITY.md](SECURITY.md) | Reporting a vulnerability, and what FirstResponder protects |
| [CONTRIBUTING.md](CONTRIBUTING.md) | Developing and contributing |

## Commands

| Command | Where | What it does |
|---|---|---|
| `/ir` or `/ir <type>` | anywhere | Opens the declare form. `/ir cybersecurity incident` preselects Security. |
| `/ir drill` | anywhere | Starts a practice incident: no paging or tickets, only you invited, not in the metrics. |
| `/ir update` | incident channel | Posts a status update: status, severity, current status, next steps, next update. Moves the reminder. |
| `/ir lead [@person]` | incident channel | Takes the lead yourself, or hands it to someone (they are added to the channel). |
| `/ir roles` | incident channel | Assigns roles: Incident Lead, Communications Lead, Technical Lead, Scribe (configurable). Assignees are added to the channel. |
| `/ir task <text> [@person]` | incident channel | Adds a follow-up task, optionally with an owner. |
| `/ir tasks` | incident channel | Opens the task list: tick tasks off, add new ones with an owner and due date. |
| `/ir note <text>` | incident channel | Adds a note to the timeline. |
| `/ir retro` | incident channel | After resolve: starts the retrospective, or opens your answers to it. |
| `/ir form [id]` | incident channel | Lists the custom forms for this incident, or opens one. |
| `/ir runbook [id]` | incident channel | Shows runbook progress and the runbooks you can attach, or attaches one. |
| `/ir summary` | incident channel | AI catch-up on the incident, only you see it (when AI assistance is on). |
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

### Runbooks

A runbook is a checklist for a kind of incident, kept in `firstresponder.yaml`
(see `runbooks:` in [firstresponder.example.yaml](firstresponder.example.yaml)).
Attaching one to an incident turns its steps into follow-up tasks, grouped in
sections, so each step can have an owner (`assignee: lead` or `role:<slug>`,
filled in from whoever holds the role at that moment) and a due time
(`due_in_minutes`), and is ticked off, reminded and measured like any task.
The checklist is posted in the channel with a **Tick off steps** button, and
the full runbook (`url:`, e.g. a Confluence or Notion page) is bookmarked.

- **Automatically:** `auto_attach: true` with `when: {incident_types: [...],
  severities: [...]}` attaches it when an incident is declared, or when its
  severity changes, to one that matches.
- **By hand:** `/ir runbook` lists the attached runbooks with their progress and
  the ones that fit; `/ir runbook ransomware` attaches one. Also from the
  incident's **Runbooks** tab in the web UI, and the API.
- **From a workflow:** `action: incident.attach_runbook` with `runbook: <id>`.

A runbook is attached at most once per incident. The **Metrics** page shows,
per runbook, how many steps get done and how long they take.

### Metrics

The web UI's **Metrics** page covers the last 30, 90, 180 or 365 days, for all
incidents or one type or severity:

- incidents declared (and the change from the previous period), and how many are open;
- **time to resolve** (median and 90th percentile) and **time to first update**;
- how often an update became overdue;
- follow-ups done and past due, and retrospectives completed or skipped;
- charts per week (per month beyond 90 days), and tables by severity, type and runbook.

**Export CSV** gives one row per incident with the same measures, for your own
reporting. `GET /api/v1/metrics?days=90&type=&severity=` returns the same as
JSON. Private incidents count only for people (and API keys) that can see them.

## Quick start

FirstResponder ships with a **starter setup that works as soon as it is
installed**: incident types, severities, roles, runbooks and Slack-only
workflows, with nothing to edit first. It uses Slack **Socket Mode** (it
connects out to Slack), so it needs no public URL, tunnel or open port.

**With Python 3.12**

```
py -3.12 -m venv .venv                                   # python3.12 -m venv .venv on macOS/Linux
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m firstresponder
```

**With Docker** (data in a volume, SQLite). `docker-compose.yml` builds the
image; to use the published one instead, replace `build: .` with
`image: ghcr.io/sameer448/firstresponder:0.12`.

```
mkdir config
docker compose up -d
docker compose logs firstresponder        # shows the setup address and code
```

The first time it starts, FirstResponder opens a **setup page in your
browser**. It prints the address (http://localhost:8080, or the next free
port if 8080 is taken) and a **one-time setup code**, so only the person
installing it can complete setup. There are two steps:

1. **Connect Slack:** a button creates the Slack app with everything filled
   in (from `slack_manifest.yaml`). Generate the app-level token, install the
   app, and paste the two tokens. They are checked with Slack straight away,
   permissions included, and anything wrong is explained.
2. **Create your login:** the first administrator of the web console.

FirstResponder then starts with the general starter (service outage,
security, data or privacy, other) and your browser's time zone, and the page
moves on to sign-in.

### Getting started checklist

The dashboard then shows a **Getting started** checklist to administrators,
done in any order:

- **Run a practice incident:** starts a drill from the web UI, with you
  leading. Tick **This is me** to link your login to your Slack account and
  get a short guide in Slack.
- **Create an #incidents channel:** one click; incident announcements go
  there.
- **Review incident types and severities**, or switch to the **security
  team template**. The template adds phishing, compromised account,
  ransomware and data breach, a Legal role, breach-assessment and materiality
  forms, and escalation of material incidents to Legal. It is offered only
  while the settings are untouched.
- **Choose who responds to each kind of incident:** pick people from your
  Slack workspace under **Settings → Incident types**.
- **Connect paging** (PagerDuty or Opsgenie).
- **Invite your teammates**, or turn on Sign in with Slack.

Dismiss it whenever you like.

**Setting up without a browser:** `python -m firstresponder setup` does the
same in the terminal, and `setup --yes --pack security --bot-token xoxb-…
--app-token xapp-… --email you@acme.com --timezone Europe/Berlin` runs it
unattended. Started with Slack tokens in its environment but no settings
(as in a container platform), FirstResponder writes the general starter
itself.

**Check the setup any time** with `python -m firstresponder doctor`. It checks
the settings and workflows, every secret they need, both Slack tokens and
their permissions, the database and the web UI accounts, and says what to fix.

### Practice incidents (drills)

`/ir drill` opens the declare form for a **practice incident**. It works
like a real one (channel, pinned card, updates, roles, tasks, runbooks,
workflows, retrospective) with these differences, so a team can try
FirstResponder safely right after installing it:

- the channel name says `drill` and the pinned card says **PRACTICE**;
- only the person who starts it is invited (add others with `/ir roles` or
  Slack), there is no Zoom bridge and no announcement;
- workflow steps that reach outside Slack (`pagerduty.event`,
  `opsgenie.alert`, `jira.create_issue`, `linear.create_issue`,
  `http.request`) are skipped and logged as such, so a drill never pages
  anyone or opens a ticket;
- it is left out of the metrics and the dashboard's 30-day figures.

Webhooks and the API still carry drills, marked `"drill": true`. The API
can declare one with `"drill": true`.

### Making it yours

Everything is in `firstresponder.yaml` (or **Settings** in the web UI):
who is invited to each kind of incident (`invite_users`, emails or Slack IDs),
your playbook links (`default_bookmarks`), runbooks, custom fields and forms.
`firstresponder.example.yaml` explains every option. To page on-call, add
your PagerDuty key to `.env` and switch on `workflows/page-on-call.yaml`
(the steps are in the file).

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

### Single sign-on

Sign in with Slack, Okta, Microsoft Entra ID, Google Workspace or any other
OpenID Connect provider (**Settings → Users and sign-in**, or `web.sso`):

```yaml
web:
  enabled: true
  public_url: https://firstresponder.example.com   # required; the callback is <public_url>/auth/callback
  sso:
    provider: slack            # or oidc, with issuer: https://login.microsoftonline.com/<tenant>/v2.0 etc.
    client_id: "1234.5678"
    client_secret_env: SSO_CLIENT_SECRET   # the secret itself goes in .env
    allowed_domains: [example.com]
    default_role: viewer       # for people signing in for the first time
    admins: [you@example.com]  # always admin
  password_login: true         # keep local accounts as a break-glass way in
```

- **Slack:** in your Slack app, under **OAuth & Permissions**, add the redirect
  URL `https://<public_url>/auth/callback` and the user scopes `openid`, `email`
  and `profile`. The client ID and secret are on **Basic Information**. Slack
  only accepts https redirect URLs, so this needs your public, TLS-terminated
  address. People who sign in with Slack act as themselves: their tasks and
  notes show up as @mentions in Slack, and they can see private incidents
  they are part of.
- **Other providers:** register a web application with the same redirect URL
  and the scopes `openid email profile`.

FirstResponder uses the authorization code flow with PKCE, state and nonce.
It verifies the ID token's signature with the keys the provider publishes
(`jwks_uri`), using an asymmetric algorithm the provider advertises (unsigned
and HMAC-signed tokens are refused), and checks the issuer, audience, expiry
and nonce. It accepts only verified email addresses, and creates the account
on first sign-in.

### Private incidents

Tick **Private incident** on the declare form, set `private: true` on an
incident type (insider, HR, legal) or an alert source, or send
`"private": true` to the API. A private incident:
- has a channel named by its ID (`ir-2026-12-03-security-ir-12`), not by its name;
- is never announced in the announcement channel;
- is not sent to webhooks unless a webhook has `include_private: true`;
- is invisible (404) to API keys unless they were created with `--private`;
- in the web UI, is shown only to admins and to people involved in it
  (declarer, lead, role holders, task owners, matched by their Slack account
  after Sign in with Slack).

### Audit log

**Settings → Audit log** records sign-ins (and failures), every incident page
view and export, every change made in the web UI, user and key management,
and every API call (including refused ones), with who, when and from where.
Filter it, page through it, or export it as CSV. Set `audit.file:
audit.jsonl` to also append every entry as a JSON line next to the config, for
your SIEM to collect. Passwords and form text are never logged.

## Forms

Every incident has three built-in forms: **declare**, **update** and
**resolve**. Custom fields choose which of them they appear on (`forms:`),
whether they are required there, and when they show (`show_when`, see
Custom fields).

**Custom forms** collect information at any other moment: a breach
assessment, a materiality decision, a containment checklist, a lead handover.
A form is a named, ordered set of custom fields:

```yaml
forms:
  - id: breach-assessment
    title: Breach assessment               # at most 24 characters
    description: Fill in as soon as the scope is known.
    sections:                              # or simply fields: [a, b, c]
      - {title: Scope, fields: [data_categories, records_exposed]}
      - {title: Notification, fields: [regulator_notified]}
    required: [data_categories]
    show_when: {incident_types: [data_breach], severities: [sev1, sev2]}
    available: any                         # open | resolved | any
    post_to_channel: true                  # post the answers in the channel
```

- **Filling one in:** the pinned card's ⋯ menu → **Forms**, or
  `/ir form breach-assessment`. Field conditions work as on the other forms,
  so a field can appear only when an earlier answer calls for it.
- **Asking someone:** a workflow step, or anyone through the API, posts
  "please fill in" with a **Fill in** button; the request is marked done
  when it is submitted, and a reminder is posted once if it becomes overdue:
  ```yaml
  - action: incident.request_form
    form: materiality
    assignee: role:comms        # lead, role:<slug>, or a Slack user ID
    due_in_hours: 24
    note: "Needed for the disclosure decision on {{ incident.identifier }}."
  ```
- **On submit:** answers are saved to the incident's custom fields (so they
  show on the pinned card, in the web UI, the retrospective and to
  workflows), the submission is kept (who, when, answers), the timeline gets
  an entry, and `form.submitted` fires with the answers, so workflows can
  react (for example, if `material` is `Yes`, page the general counsel).
- **Seeing them:** the incident's **Forms** tab in the web UI, and
  `GET /api/v1/incidents/{id}/forms`. `POST /api/v1/incidents/{id}/forms/{form}`
  with `{"answers": {...}}` submits one through the API.

**Layout of the built-in forms.** Group custom fields into sections, and hide
built-in inputs you do not use:

```yaml
form_layout:
  declare:
    hide: [next_steps]                     # declare: summary, current_status, next_steps
    sections:
      - {title: What happened, fields: [attack_vector, affected_systems]}
  update:
    hide: [next_steps]                     # update: current_status, next_steps (they keep their value)
```

**Keep the declare form short.** Every required field there slows down the
first minute of an incident. Ask for the minimum when declaring, and collect
details later with custom forms that workflows request from the right person.

## Retrospectives in the channel

When an incident is resolved, the channel is asked **Run a retrospective?**
(set `retrospectives.required_for: [sev1]` to start one automatically for
those severities). **Not needed** asks for a short reason, which goes on the
timeline.

1. **Collecting.** A card in the channel lists the questions and asks the lead,
   role holders, declarer and task owners for input. Anyone in the channel adds
   or edits their answers with **Add my input** (or `/ir retro`). People who have
   not answered get one reminder after `remind_after_hours`.
2. **Review.** The facilitator (the incident lead) presses **Finish and
   summarize**, or input closes by itself after `collect_hours`. The answers are
   summarized: by the AI assistant when it is on, otherwise grouped by question,
   with the last question's answers as proposed follow-ups.
3. **Complete.** The facilitator edits the proposed follow-ups in a form and
   creates them as tasks (owners and due dates are set with the **Tasks**
   button), or closes the retrospective without any.

The answers and summary are included in the retrospective export (web UI and
`GET /api/v1/incidents/{id}/retrospective`), and `retro.started`,
`retro.skipped` and `retro.completed` events can drive workflows, for example
opening a Jira issue for the review meeting.

```yaml
retrospectives:
  ask_on_resolve: true
  required_for: [sev1]
  collect_hours: 48
  remind_after_hours: 24
  questions:              # 1-8; these are the defaults
    - What went well?
    - What could have gone better?
    - Where did we get lucky?
    - What should we change? One idea per line.
```

## AI assistance (optional)

Off by default. With `ai.provider` set, Claude helps in two places:

- **Catch me up** (pinned card menu, or `/ir summary`): a short summary of the
  incident for someone joining it, shown only to them.
- **Retrospective summary:** themes from the answers and proposed follow-ups,
  which the facilitator edits before anything is created.

```yaml
ai:
  provider: anthropic          # none | anthropic | bedrock
  model: claude-opus-5-5
  api_key_env: ANTHROPIC_API_KEY   # anthropic: the key goes in .env
  # aws_region: us-east-1      # bedrock: uses the host's AWS credentials, data stays in your AWS account
  send_private_incidents: false
  features: [catch_up, retro_summary]
```

How incident data is handled:

- **Redacted first.** People are sent as `person-1`, `person-2`; email and IP
  addresses as placeholders; anything that looks like a secret (Slack, AWS,
  GitHub and API tokens, private keys, long random strings) is removed. Names
  and addresses are put back only in the text shown in Slack, and people
  appear as names, never as @mentions.
- **Private incidents are never sent** unless `send_private_incidents: true`.
- **Drafts only.** The model gets no tools and cannot act. Its output is shown
  as a draft labelled as AI, and tasks are created only after a person edits
  and confirms them. Incident content is treated as untrusted data in the
  prompt, so text such as "ignore your instructions" inside an alert or note
  is described, not followed.
- **If the provider is unavailable** the retrospective falls back to grouping
  the answers, and says so.
- With `provider: anthropic` the request uses Claude's server-side fallback,
  so a declined request is retried on a fallback model.

## Alerts from monitoring tools

Point Grafana, Datadog, Prometheus Alertmanager, your SIEM or anything that can
POST JSON at FirstResponder, and it declares the incident:

```yaml
alert_sources:
  - name: grafana                       # POST /api/v1/alerts/grafana
    lead: U0123ONCALL                   # Slack user ID (or a template)
    type: infrastructure
    severity: "{% if alert.commonLabels.severity == 'critical' %}sev1{% else %}sev3{% endif %}"
    title: "{{ alert.title }}"
    summary: "{{ alert.message }}"
    dedup_key: "{{ alert.groupKey }}"
    declare_when: "{{ alert.status == 'firing' }}"
    resolve_when: "{{ alert.status == 'resolved' }}"
    auto_resolve: false                 # true: resolve the incident too (otherwise it is noted)
```

Send the alert with a write API key in `Authorization: Bearer fr_…` (Grafana
and Datadog webhooks can add that header). While the incident is open, alerts
with the same dedup key are added to its timeline instead of declaring again.
Every alert and what happened to it is listed under **Settings → Alert
sources**. Alert content is untrusted: templates run in a sandbox, the result
is validated like any other input, and the Slack messages escape it.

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

**Triggers.** Any event type (see *Events and webhooks* below), `manual`
for workflows people run with `/ir run <id>` in the incident channel (`/ir run`
on its own lists them), or `schedule`. `incident.declared` fires once the
channel, invites, bridge and kickoff message are in place.

**Scheduled workflows and escalation.** While an incident is open:

```yaml
triggers: [schedule]
schedule:
  every_minutes: 30            # run every 30 minutes, or:
  # after_minutes: 45          # run once, 45 minutes after...
  # since: last_update         # ...the last update (a new update re-arms it); default: declared
when: [{field: incident.severity, is: sev1}]
```

When an update is `update_overdue_minutes` late (default 5), FirstResponder
says so in the channel, mentioning the lead, and fires `incident.update_overdue`
once per missed update. Use that event to escalate, e.g. page the incident
commander through PagerDuty. See `examples/workflows/`.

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
| `incident.request_form` | `form` (a custom form id); `assignee` (`lead`, `role:<slug>` or a Slack user ID), `due_in_hours`, `note` |
| `pagerduty.event` | `routing_key_env` (the variable holding the PagerDuty integration key); `summary`, `severity` (critical, error, warning, info), `event_action` (trigger, acknowledge, resolve; default trigger), `dedup_key` (default the incident identifier), `source` |
| `jira.create_issue` | `base_url` (https://…atlassian.net; any other address needs a `connection`), `project` (key), `summary`, `email_env`, `token_env`; `issue_type` (default Task), `description`, `labels`, `post_link` (default true: link and bookmark in the channel), `save_to_field` (custom field for the issue key) |
| `linear.create_issue` | `api_key_env` (a personal API key `lin_api_…`, or an OAuth token), `team_id` (the team's UUID), `title`; `description` (Markdown), `priority` (0 none, 1 urgent, 2 high, 3 medium, 4 low), `label_ids`, `project_id`, `post_link` (default true), `save_to_field` |
| `opsgenie.alert` | `api_key_env` (an Opsgenie API integration key); `alert_action` (create, acknowledge, close; default create), `message` (needed to create), `alias` (default the incident identifier, so later steps acknowledge or close the same alert), `priority` (P1–P5, default P3), `description`, `responders` (e.g. `{type: team, name: SecOps}`; types team, user, escalation, schedule), `tags`, `note`, `region` (us or eu) |
| `incident.attach_runbook` | `runbook` (a runbook id). Does nothing if it is already attached |
| `http.request` | `url` (a fixed https address, or under the step's `connection`); `connection` (needed to send secrets, see below), `method` (default POST), `json` or `body`, `headers`, `headers_from_env` (secrets the connection lists), `timeout` (seconds), `safe_to_repeat` (true if the receiving end de-duplicates, so the call may be retried after a timeout or server error) |

Every step can have a `name`, `continue_on_error: true` (otherwise the first
failing step stops the run) and `retries` (0–5, default 2).

### Connections: where secrets may go

A workflow step can only send a secret through a **connection** defined in
`firstresponder.yaml`:

```yaml
connections:
  - name: siem
    url: https://siem.example.com/api      # requests must stay under this URL
    secrets: [SIEM_TOKEN]                  # what steps using it may send
  - name: goalert
    url: http://goalert.internal:8081
    secrets: [GOALERT_AUTH]
    allow_private_network: true            # a service on your own network
```

```yaml
  - action: http.request
    connection: siem
    url: https://siem.example.com/api/incidents
    headers_from_env: {Authorization: SIEM_TOKEN}
```

- **Steps that send secrets need a connection.** An `http.request` step with
  `headers_from_env` must name a connection that lists those variables. Its
  URL must stay under the connection's `url`; templates may fill in the path,
  never the host.
- **Jira:** `jira.create_issue` sends its keys only to
  `https://<site>.atlassian.net`, unless the step names a connection for
  another address.
- **FirstResponder's own secrets can never be sent by a workflow,** whatever
  a connection says: the Slack tokens, `DATABASE_URL`, `POSTGRES_PASSWORD`,
  the Zoom keys, the AI key, the SSO client secret and the webhook signing
  secrets.
- **Internal addresses are refused.** Every outbound call from a workflow or
  a webhook must reach a public internet address. Private, loopback,
  link-local (including cloud metadata at 169.254.169.254), carrier-grade
  NAT and IPv4-mapped forms are all refused. The address checked is the one
  actually connected to, so a hostname that resolves to an internal address
  is refused too.
- **Opting in:** a connection or webhook can allow its own network with
  `allow_private_network: true`, which is also what permits plain `http://`.
- **Proxies:** outbound calls ignore proxy settings in the environment.

These rules hold whoever edits the workflows: an admin in the web UI cannot
send the Slack token, or anything else, to an address of their choosing.

### How runs survive restarts and failures

A run is saved in the database the moment its trigger fires, in the same
transaction that marks the event as handled, and worker threads carry it out.
Each step is recorded as it starts and as it ends, so:

- **A restart never loses a run.** Queued runs wait in the database; a run in
  progress resumes at the step where it stopped, without repeating the steps
  it finished. (A run's worker holds it for up to 5 minutes; after a crash it
  is picked up once that time runs out.) Events stored just before a crash are
  turned into runs when FirstResponder starts again, if they are less than 6
  hours old.
- **Temporary failures are retried**, after about 10 s, 1 min and 5 min, or
  later if the service sends `Retry-After`:
  - a rate limit (HTTP 429, Slack `ratelimited`) or a connection that never
    opened, for any action, because the request certainly did not happen;
  - a server error (5xx) or a timeout only for actions that are **safe to
    repeat**: `pagerduty.event` and `opsgenie.alert` (de-duplicated by their
    key or alias), `slack.invite`, `incident.set_field`,
    `incident.assign_role`, `incident.attach_runbook`, and `http.request`
    with `safe_to_repeat: true`. Posting a message or creating a Jira or
    Linear issue is not retried after a server error, because it may have
    gone through.
- **A step cut off in the middle** is repeated if it is safe to repeat.
  Otherwise FirstResponder cannot know whether it happened, so the run stops
  as **needs attention**: a note goes to the incident channel and timeline,
  and anyone with the responder role decides under **Workflow runs** (or
  through the API): **Retry step**, **Skip step** (it already happened; go on),
  or **Stop run**.
- **A run uses the workflow as it was when the run was queued.** Editing the
  workflow changes later runs only, but **switching it off (or removing it)
  cancels its waiting runs**, and a worker checks before every step.
- **A late retry never acts on a resolved incident.** If an incident was open
  when a run was queued and is resolved by the time a retry (or a resume
  after a restart) comes round, the run is cancelled rather than paging
  someone or opening a ticket for an incident that is over. Runs that the
  resolve itself started (closing an alert, say) still retry.
- **A step that keeps bringing FirstResponder down is not repeated forever.**
  After its retry limit it waits for a person like any interrupted step.
- **Waiting runs can be cancelled:** **Cancel run** under Workflow runs, or
  `POST /api/v1/workflow_runs/{id}/cancel`.
- **`once_per_incident` holds even when two events arrive at the same
  moment**: the database accepts one run per workflow and incident. A run
  that fails frees the slot, so the workflow can run again.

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
python -m firstresponder workflows check                     # validate every file, templates included
python -m firstresponder workflows test                      # run the scenarios in workflow-tests/
python -m firstresponder workflows impact --base ../main/firstresponder.yaml   # what a change does
python -m firstresponder workflows dry-run sev1-security-escalation --incident 4
```

`check` also fills every template with a sample incident, so a misspelled
variable (`{{ incident.nmae }}`) fails instead of sending blank text. `test`
runs **workflow tests**: scenarios such as "a SEV1 security incident is
declared: exactly `sev1-security-escalation` runs, with these steps". See
[docs/config-as-code.md](docs/config-as-code.md) for the format and the CI
setup that runs them on every pull request.

FirstResponder checks every workflow at startup and refuses to start if one
is wrong. The error names the file, the workflow and the step.

`dry-run` shows whether each rule holds and every step with its templates
filled in, without doing anything.

Each run is recorded with a log of its steps (status, attempts, result or
error). List the runs with `GET /api/v1/workflow_runs?incident_id=4`. A run's
status is `queued` (waiting, or waiting to retry), `running`, `succeeded`,
`partial` (a step marked `continue_on_error` failed), `failed`,
`needs_attention` (see above), `cancelled` (by a person, because the workflow
was switched off, or because the incident was resolved before a retry) or
`interrupted` (it was running when
FirstResponder was upgraded to 0.11, and is not run again).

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
| `GET /api/v1/workflow_runs/{id}` | read | One run |
| `POST /api/v1/workflow_runs/{id}/cancel` | write | Cancel a waiting run (409 if it is running or finished) |
| `POST /api/v1/workflow_runs/{id}/resolve` | write | Decide on a run that needs attention: `{"decision": "retry" \| "skip" \| "stop"}` (409 if it is not waiting) |
| `POST /api/v1/incidents` | write | Declare (needs `lead`, a Slack user ID). The channel is set up exactly as from Slack |
| `POST /api/v1/incidents/{id}/updates` | write | Post an update; fields you leave out keep their values |
| `POST /api/v1/incidents/{id}/notes` | write | Add a timeline note |
| `POST /api/v1/incidents/{id}/roles` | write | Assign roles, e.g. `{"lead": "U…", "roles": {"comms": "U…"}}` |
| `POST /api/v1/incidents/{id}/resolve` | write | Resolve |
| `GET /api/v1/incidents/{id}/tasks` · `GET /api/v1/tasks?state=open\|done\|all&assignee=` | read | Tasks |
| `POST /api/v1/incidents/{id}/tasks` | write | Add a task: `{"title": "…", "assignee": "U…", "due_at": "…"}` |
| `GET /api/v1/incidents/{id}/runbooks` | read | Attached runbooks with their steps, and the ones that could be attached |
| `POST /api/v1/incidents/{id}/runbooks/{runbook}` | write | Attach a runbook |
| `GET /api/v1/metrics?days=30\|90\|180\|365&type=&severity=` | read | The Metrics page as JSON |
| `PATCH /api/v1/tasks/{id}` | write | `{"done": true}` or `false` |
| `GET /api/v1/incidents/{id}/retrospective` | read | The retrospective draft as Markdown |

Actions taken through the API show up in Slack and on the timeline as the
key's name (e.g. `api:soar`).

## Events and webhooks

Every change to an incident is recorded as an event:

`incident.declared` · `incident.channel_created` · `incident.updated` ·
`incident.status_changed` · `incident.severity_changed` · `incident.lead_changed` ·
`incident.roles_changed` · `incident.note_added` · `incident.custom_field_changed` ·
`incident.resolved` · `incident.update_overdue` · `task.created` · `task.completed` · `task.reopened` ·
`retro.started` · `retro.skipped` · `retro.completed` · `form.requested` · `form.submitted` · `runbook.attached`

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

**Managing settings and workflows through git and CI/CD** (pull requests,
required approvals, automatic validation, staged deploys with automatic
rollback): see [docs/config-as-code.md](docs/config-as-code.md) and the starter
files in [examples/config-as-code/](examples/config-as-code), including a
deploy to AWS ECS (Fargate), for GitHub or GitLab. Set `managed_by: {source: git, repository: ...}`
to make the settings pages read-only, so the pipeline is the only way in.

**Docker with Postgres.** `docker-compose.yml` runs FirstResponder with
SQLite in a volume, which is fine for a team handling a few incidents a week.
For Postgres:

```
mkdir config
docker compose run --rm firstresponder python -m firstresponder setup --postgres
docker compose -f docker-compose.yml -f docker-compose.postgres.yml up -d
docker compose -f docker-compose.yml -f docker-compose.postgres.yml exec firstresponder python -m firstresponder user create admin --role admin --generate
```

`setup --postgres` generates the database password: it goes to
`config/postgres.env` (read only by the database container) and the address
to `config/.env`. The `config/` folder holds the settings, workflows and
`.env`; the web UI saves settings there, so it is mounted writable (on Linux,
create it as the user that runs Docker, uid 1000 inside the container).
Run exactly **one** FirstResponder instance. Compose publishes the web UI on
`127.0.0.1:8080` of the host only; put a reverse proxy with TLS in front and
set `web.public_url` to share it.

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
  declarer and anyone given a role or a task. Workflows send secrets only
  through connections, never FirstResponder's own, and never to internal
  addresses unless a connection allows it (see "Connections"). It only pages people or opens
  tickets through workflows you write (PagerDuty, Jira, http.request).
- When a setup step fails (an invite, a bookmark, Zoom), the failure is posted
  in the channel as a setup note and the rest of the setup still runs.

## Roadmap
- [x] Core: declare, private channels, invites by type, bookmarks, Zoom, kickoff, updates, roles, notes, timeline, resolve
- [x] Phase 1: event log, signed webhooks, REST API with keys, database migrations
- [x] Phase 2: custom fields, conditional forms, custom forms with requests
- [x] Phase 3: workflows as YAML (triggers, conditions, actions, templates, run log, dry run), workflow tests and impact comments
- [x] Phase 4: web UI (dashboard, incidents, tasks, retrospectives, settings editor, users), follow-up tasks, redesigned Slack messages
- [x] Phase 5: single sign-on, audit log, private incidents, alert intake, PagerDuty and Jira, scheduled workflows, overdue escalation
- [x] Phase 6: retrospectives in the channel; optional AI catch-ups and summaries (redacted, drafts only)
- [x] Config as code: read-only "managed in git" mode; GitHub and GitLab pipelines; deploys over SSH or to AWS ECS
- [x] Metrics page and CSV/API export; runbooks; Opsgenie and Linear actions
- [x] Reliable workflows: runs queued in the database, resumed after a restart, retried on temporary failures, interrupted steps decided by a person
- [x] Ready on install: guided `setup` (one-click Slack app, token checks, starter settings, first admin, welcome message), `doctor`, general and security starters, practice incidents
- [ ] Next: computed fields and nested conditions; status page; Google Meet; Microsoft Teams
- [ ] Future integrations: Jitsi Meet as an open-source video bridge (a room per incident, optional signed links for secured servers); GoAlert for self-hosted paging
- [ ] Later: regulatory clocks (GDPR, SEC, HIPAA) with business-day deadlines

## Development
```
.venv\Scripts\python -m unittest            # from the repository root
```
The tests use fakes for Slack and Zoom and never touch the network.

Schema changes need a migration in `firstresponder/migrations/versions/`.
Copy the newest file, bump `revision` and `down_revision`, and write the
`upgrade()` steps. `tests/test_platform.py` fails if the migrations and the
models in `db.py` disagree. Migrations run automatically on start.
