# FirstResponder: implementation review

State of FirstResponder **0.11.0** on `main` (2026-12-13): what is built, how
well it has been verified, and the points that most need a reviewer's eye.
[architecture.md](architecture.md) explains how each part works inside;
[CHANGELOG.md](../CHANGELOG.md) lists the changes by version.

---

## 1. What it is

FirstResponder is a self-hosted incident management tool built around Slack,
in the spirit of Rootly or incident.io. Someone declares an incident in Slack;
FirstResponder opens a channel, invites the right people, keeps the timeline,
prompts for updates, runs automation written in YAML, and tracks follow-ups,
runbooks and retrospectives. A web UI and a REST API sit on the same data.

- **Stack:** Python 3.12, Slack Bolt (Socket Mode), SQLAlchemy 2 with Alembic
  migrations, FastAPI with server-rendered Jinja templates, SQLite by default
  or PostgreSQL.
- **No public URL needed:** Slack uses Socket Mode (outbound only). The web UI
  and API listen locally unless put behind a reverse proxy.
- **Ready on install:** `python -m firstresponder setup` connects Slack,
  writes a starter configuration, creates the first admin and sends a welcome
  message. `doctor` checks the setup.
- **Tests:** 268, all passing (`python -m unittest`). They use fakes for
  Slack, HTTP services and the model; nothing calls the network.

## 2. Features

| Area | What exists |
|---|---|
| Incident lifecycle | Declare (Slack, web API, alerts), private channels, invites by type, bookmarks, Zoom, pinned kickoff card with buttons, updates with reminders and overdue escalation, roles, notes, timeline, resolve |
| Practice incidents | `/ir drill`: marked PRACTICE, only the declarer invited, no announcement or bridge, outside calls skipped, left out of the metrics |
| Custom fields and forms | Typed fields shown by type or severity; named forms filled in any time or requested from a person with a due time |
| Runbooks | Checklists whose steps become assigned, due tasks; auto-attach by type or severity |
| Workflows | YAML triggers, rules and steps; Slack, incident, PagerDuty, Opsgenie, Jira, Linear and HTTP actions; manual and scheduled triggers; dry run; scenario tests and pull request impact reports |
| Reliable runs | Queued in the database; resumed after a restart; retries with backoff for temporary failures; interrupted unsafe steps wait for a person (retry, skip, stop); race-safe `once_per_incident` |
| Retrospectives and AI | Retros in the channel; optional AI catch-ups and retro summaries (redacted, drafts only, off by default) |
| Metrics | Time to resolve and first update, overdue rate, follow-ups, retros, per type, severity and runbook; CSV and API |
| Web UI | Dashboard, incidents, tasks, workflow runs, metrics, settings editor with history; viewer, responder and admin roles; SSO (OIDC); audit log; strict CSP, CSRF |
| API and webhooks | REST v1 with scoped keys; signed, retried outbound webhooks; alert intake |
| Config as code | `managed_by: git` read-only mode; GitHub and GitLab pipelines; deploys over SSH or to AWS ECS |
| First run | `setup` wizard, `doctor`, general and security starter packs, Docker quick start (SQLite) and Postgres option |

## 3. Verification status

| Area | Status |
|---|---|
| Unit and integration tests | 268 passing; fakes only |
| Web UI | Smoke test renders 72 pages against real data with no errors and no inline styles |
| Slack | Running against a test workspace; `setup` and `doctor` run end to end against it (token and scope checks) |
| Database migrations to 0011 | Applied to a real SQLite database; upgrade from a populated 0009 database tested |
| Durable runs | Crash recovery, lease fencing, retries and an 8-thread claim race tested on SQLite; real worker threads tested |
| Opsgenie, Linear, Jira, PagerDuty | Local fake servers only, not real accounts |
| PostgreSQL | **Not run.** Queries are standard (`ON CONFLICT DO NOTHING … RETURNING`, conditional `UPDATE`), but there is no Postgres here or in CI |
| Docker images and compose files | **Not built or run** (no Docker on the development machine) |
| GitHub, GitLab and ECS pipelines | Lint-checked, helper scripts tested; **not run end to end** |
| Welcome message | Code path tested with a fake; not sent to a real user yet |

## 4. Open points

**Security (fix before outside organisations use it)**
1. **Workflow HTTP calls can reach any host with any secret.** An
   `http.request` step can name any environment variable in
   `headers_from_env` and send it to any https address. Anyone who can edit
   workflows, which means any admin in web-managed mode, could send the Slack
   token elsewhere. Calls can also reach private and cloud-metadata
   addresses. Needs named connection profiles (approved host plus the secrets
   it may use) and a destination policy.
2. **SSO ID token signatures are not verified.** Issuer, audience, expiry and
   nonce are checked over verified TLS, which OIDC Core 3.1.3.7 permits. Add
   JWKS signature checks with a maintained library.
3. **Restricted incidents:** admins can read every incident. Per-incident
   access (grants for private and restricted incidents) is the next larger
   piece of work.
4. **AI redaction is pattern-based** and misses IPv6 addresses and phone
   numbers. It is off by default.
5. **The test workspace's Slack tokens** were exposed in an early chat and
   should be rotated.

**Workflow reliability (follow-ups from the 0.11 review)**
6. **A delayed retry can fire after the incident is resolved.** For example, a
   PagerDuty trigger waiting to retry could open a page after the resolve.
   Retries should re-check that the incident is open, or be cancelled by the
   matching close step.
7. **Disabling a workflow does not stop its queued runs,** and there is no
   **Cancel** for queued or retrying runs.
8. **No crash-loop limit:** a safe-to-repeat step that crashes the process is
   repeated on every restart. Recovery should stop after the retry limit.
9. **A run interrupted by a crash waits up to 5 minutes** (its lease) before
   it resumes. A shorter lease with renewal during long steps would cut that.
10. **No health signal:** `/healthz` does not report worker liveness, queue
    depth or runs that need attention.
11. **Runs that need attention can wait forever** (one notice, no reminder),
    and they hold their `once_per_incident` slot.
12. **An incident change and its event are two transactions.** A crash
    between them loses the event. Fixing it needs a unit-of-work refactor.

**Product and operations**
13. **Releases and images:** there is no published image yet. The
    config-as-code examples pin `FIRSTRESPONDER_REF: v0.11.0`, which needs the
    `v0.11.0` tag.
14. **Single instance only;** high availability needs the work in point 12
    and Postgres-tested workers.
15. **Opsgenie:** Atlassian has announced end of support (around April 2027).
    For a free, self-hosted pager, GoAlert can be reached with `http.request`
    today; a dedicated action is planned.
16. **Not built yet:**
    - computed fields and nested conditions;
    - a status page;
    - Google Meet;
    - Microsoft Teams;
    - regulatory clocks (GDPR, SEC, HIPAA), deferred on purpose.

## 5. Where to start reading

1. `firstresponder/service.py`: every incident change.
2. `firstresponder/workflows.py`: the engine, durable runs and the actions.
3. `firstresponder/config.py`: the settings schema and validation.
4. `firstresponder/onboarding.py` and `firstresponder/starter/`: the first run.
5. `firstresponder/web/app.py`, `web/auth.py` and `sso.py`: the web surface.
6. `firstresponder/api.py` and `apikeys.py`: the API and key scopes.
7. `firstresponder/ai.py`: what is sent to a model, and redaction.
8. [config-as-code.md](config-as-code.md): the deployment model.
