# Managing FirstResponder as code

This guide sets up FirstResponder so that every change to its settings and
workflows goes through a git repository and a CI/CD pipeline:

1. someone proposes a change in a pull request;
2. CI checks it automatically;
3. the right people approve it;
4. the pipeline deploys it, checks that FirstResponder came back healthy, and
   rolls back on its own if it did not.

It is written for the platform or security engineers who set the pipeline up,
and for the incident leads who propose and review changes. Ready-to-use files
are in [`examples/config-as-code/`](../examples/config-as-code). If your team
keeps a `firstresponder-config` template repository with these files already
in place, start from it ("Use this template" on GitHub) and skip to 3.2.

Set this in `firstresponder.yaml` so the pipeline is the only way to change
settings:

```yaml
managed_by:
  source: git
  repository: https://github.com/your-org/firstresponder-config
  branch: main
```

The web console then shows every settings page read-only, with a link to the
repository, and refuses saves on the server. Users, API keys, incidents and
the workflow editor's Check and Dry run keep working (section 7).

---

## 1. How it fits together

```
 engineer            Git host (GitHub)                          FirstResponder host
 ────────            ─────────────────                          ───────────────────
 edit YAML ──► pull request ──► CI: lint, validate, secret scan
                    │
                    ▼
            review by code owners (required)
                    │  merge to main
                    ▼
            deploy job ──► staging ──► approval ──► production ──► ssh: firstresponder-deploy <sha>
                                                                      │ 1. refuse if the server has
                                                                      │    unreviewed web UI changes
                                                                      │ 2. validate <sha> with the exact
                                                                      │    version running here
                                                                      │ 3. check out <sha>, restart
                                                                      │ 4. health check; roll back on failure
```

The git repository is the source of truth. The server's copy of the settings
is a checkout of that repository and is only changed by the deploy script.

## 2. What lives in git, and what does not

| In the config repository (reviewed, versioned) | Not in git (and why) |
|---|---|
| `firstresponder.yaml`: incident types and who they invite, playbook bookmarks, severities, statuses, roles, custom fields, channel naming, reminders, webhooks, alert sources, single sign-on settings, audit settings | **Secrets.** Slack tokens, the SSO client secret, webhook signing secrets, PagerDuty and Jira keys stay in `.env` or your secret manager. The YAML only names the variable (`secret_env: WEBHOOK_SIEM_SECRET`). |
| `workflows/*.yaml`: automation, escalation, paging, ticketing and checklists (`incident.add_task` steps) | **Web UI accounts and API keys.** These are stored in the database. Manage them with `python -m firstresponder user ...` and `apikey ...`, or in the web UI. Every change is in the audit log. |
| The pipeline itself (`.github/`), code owners, the deploy script | **Incident data.** Incidents, timelines, tasks and the audit log live in the database. |

## 3. One-time setup

### 3.1 Create the config repository

Make a **separate** repository (e.g. `firstresponder-config`), private, with
this layout:

```
firstresponder-config/
├── firstresponder.yaml
├── workflows/
│   ├── sev1-security-escalation.yaml
│   └── phishing-checklist.yaml
├── workflow-tests/                    # scenarios CI runs on every pull request (section 3.4)
│   └── escalation.yaml
├── ops/
│   └── firstresponder-deploy.sh      # copied to the server once (section 3.3)
├── .github/
│   ├── CODEOWNERS
│   ├── pull_request_template.md
│   └── workflows/
│       ├── validate.yml
│       └── deploy.yml
├── .yamllint.yml
└── .gitignore
```

Start from your current settings: copy the running `firstresponder.yaml` and
`workflows/` folder into it and commit them.

`.gitignore` must exclude what FirstResponder writes next to the config at run
time:

```gitignore
audit.jsonl
*.log
.firstresponder.yaml.*
```

> **Workflow files must sit directly in `workflows/`.** FirstResponder does
> not read subfolders. Use file name prefixes to group them, for example
> `int-` for workflows that call outside systems (section 3.5 uses this).

### 3.2 Pin the FirstResponder version

The pipeline validates your YAML against a specific FirstResponder release.
Use the version you run in production, set once in `.github/workflows/validate.yml`
(`FIRSTRESPONDER_REF`). When you upgrade FirstResponder, change it in the same
pull request as any YAML the new version needs (section 9).

### 3.3 Prepare the FirstResponder host

These steps assume the Docker Compose setup from the main README, in
`/opt/firstresponder` (with `docker-compose.yml`, and a `.env` next to it for
the secrets). Because `config/` becomes a checkout of the config repository,
keep the secrets in that `.env` next to `docker-compose.yml`, not in
`config/.env`; compose passes it in. With Postgres, add
`COMPOSE_FILE=docker-compose.yml:docker-compose.postgres.yml` to that `.env`
so the deploy script's `docker compose` commands include the database (see
the 0.11 upgrade notes in [CHANGELOG.md](../CHANGELOG.md)).

1. **Make the config folder a checkout of the config repository.** Give the
   server a read-only deploy key for the config repository, then:
   ```bash
   cd /opt/firstresponder
   mv config config.before-gitops            # keep the old copy until you have checked the new one
   git clone git@github.com:your-org/firstresponder-config.git config
   ```
   Compose mounts `./config` at `/config`. FirstResponder reads
   `/config/firstresponder.yaml` and `/config/workflows/`.

2. **Install the deploy script** (outside the mounted folder, so a config change
   can never change the script):
   ```bash
   install -m 0755 config/ops/firstresponder-deploy.sh /usr/local/bin/firstresponder-deploy
   ```

3. **Create a deploy user that can do nothing else.** Generate an SSH key pair
   for CI. Its public key goes in `~deploy/.ssh/authorized_keys` with a
   *forced command*, so the key can only run the deploy script:
   ```
   command="sudo /usr/local/bin/firstresponder-deploy",no-pty,no-port-forwarding,no-agent-forwarding,no-X11-forwarding ssh-ed25519 AAAA... ci-deploy
   ```
   And in `/etc/sudoers.d/firstresponder-deploy`:
   ```
   deploy ALL=(root) NOPASSWD: /usr/local/bin/firstresponder-deploy
   ```
   The commit to deploy reaches the script as `SSH_ORIGINAL_COMMAND`, and the
   script accepts nothing but a commit hash that is on `main`.

4. **Repeat for staging.** Run a second FirstResponder against a test Slack
   workspace, prepared the same way. Slack user IDs differ between workspaces,
   so prefer email addresses in `invite_users`; IDs that do not exist in the
   test workspace only produce setup notes in the channel.

### 3.4 Continuous integration: check every change

[`validate.yml`](../examples/config-as-code/github/workflows/validate.yml)
runs on every pull request:

| Check | Catches |
|---|---|
| `yamllint` with `key-duplicates` | Duplicate keys. YAML parsers silently keep the last one, so a duplicated `severities:` would quietly replace the first. |
| `python -m firstresponder workflows check` | Everything FirstResponder itself would refuse at start-up: unknown keys, invalid slugs, a custom field depending on a field defined below it, a workflow rule that names a severity or field that does not exist, an invalid schedule, a template syntax error, an `http.request` URL that is not https, and so on. It checks the settings and **all** workflows together, so a settings change that breaks an existing workflow (removing a field or role it uses) fails here too. It also fills every template with a complete sample incident and the data each trigger really carries, so `{{ incident.nmae }}`, or `{{ event.data.to }}` in a workflow that also runs on `incident.declared`, fails instead of quietly sending blank text. It needs no Slack tokens or database, and writes nothing. |
| `python -m firstresponder workflows test` | Your **workflow tests** (below): which workflows run for each scenario, and what their steps say. |
| `gitleaks` | A token or password pasted into YAML by mistake. |

Make the `validate` job a **required status check** (section 3.5), so a change
that fails it cannot be merged.

#### Workflow tests

`workflows check` proves each workflow is valid; workflow tests prove they
**behave** as intended, and keep behaving that way when someone changes a
condition, a step or the settings. Each scenario describes an event on an
incident and what should happen. Nothing is sent: steps are filled in exactly
as a real run would, then compared.

```yaml
# workflow-tests/escalation.yaml
scenarios:
  - name: SEV1 security incident declared escalates
    event: incident.declared              # any trigger, or manual / schedule
    incident:                             # anything not given gets a sensible default
      type: security
      severity: sev1
      custom_fields: {affected_systems: [Email]}
      roles: {comms: U0123ABCD}
    expect:
      runs: [sev1-security-escalation]    # exactly these workflows, nothing else
      steps:
        sev1-security-escalation:
          count: 3
          actions: [slack.invite, slack.post_message, slack.dm]
          text_contains: "SEV1 security incident"

  - name: SEV2 security incident does not escalate
    event: incident.declared
    incident: {type: security, severity: sev2}
    expect:
      excludes: [sev1-security-escalation]   # or includes: [...] when other workflows may also run
```

Other keys: `event_data` (for example `{from: sev2, to: sev1}` on
`incident.severity_changed`; sensible defaults are filled in), `actor` (who
caused the event; a `workflow:` actor starts nothing, as at run time), and an
incident's `status`, `name`, `summary`, `lead`, `private` and `resolution`.

A scenario fails when the expected workflows do not run, unexpected ones do
(with `runs`), a step count, action list or text differs, a step cannot be
filled in, the scenario names a workflow that no longer exists (renamed or
removed), or the incident is no longer valid with the settings (for example a
severity that was removed). Starter scenarios for the example workflows are in
`examples/config-as-code/workflow-tests/`.

#### The impact comment

On every pull request, the `impact` job in `validate.yml` compares the branch
with its base and posts (then keeps updating) one comment:

```
### FirstResponder: what this change does
| Workflow                 | Change              | Triggers                                     |
| sev1-security-escalation | changed: conditions | incident.declared, incident.severity_changed |
Workflow tests: 7 of 8 pass ❌
- SEV2 security incident does not escalate: sev1-security-escalation ran, but it should not
Scenarios that behave differently from the base branch
| SEV2 security incident does not escalate | now runs `sev1-security-escalation` |
```

Reviewers see what the change *does*, not only the YAML diff. Run it locally
with `python -m firstresponder workflows impact --base ../main-checkout/firstresponder.yaml`.

### 3.5 Approvals

In the config repository's settings, protect `main`:

- Require a pull request before merging, with **at least one approval**
  (two for production-critical teams).
- **Require review from code owners.**
- Dismiss stale approvals when new commits are pushed.
- Require the `validate` status check to pass.
- Do not allow force pushes or deletions. Apply the rules to administrators too.

[`CODEOWNERS`](../examples/config-as-code/github/CODEOWNERS) routes each kind
of change to the people accountable for it:

```
*                        @your-org/incident-response-leads
/workflows/              @your-org/incident-response-leads @your-org/security-automation
/workflows/int-*         @your-org/security-engineering        # calls PagerDuty, Jira or other systems
/.github/  /ops/         @your-org/platform
```

**Deploy approval.** In the repository, create two *environments*, `staging`
and `production`. Give `production` required reviewers, for example the
incident-response leads. A merged change then deploys to staging at once and
waits for a second, explicit approval before it reaches production. The
approver can try the change in the staging workspace first.

### 3.6 Continuous deployment

[`deploy.yml`](../examples/config-as-code/github/workflows/deploy.yml) runs
after a merge to `main`: staging first, then production once approved. Each
job SSHes to its host with the deploy key, and the forced command runs
`firstresponder-deploy <commit>`. Store, per environment:

| Name | Kind | Value |
|---|---|---|
| `DEPLOY_SSH_KEY` | secret | the CI private key from 3.3 |
| `DEPLOY_KNOWN_HOSTS` | secret | the host's line from `ssh-keyscan your-host` |
| `FIRSTRESPONDER_HOST` | variable | `deploy@firstresponder.internal` |

[`firstresponder-deploy`](../examples/config-as-code/ops/firstresponder-deploy.sh)
then, on the server:

1. **Refuses commits that are not on `main`**, so only reviewed changes deploy.
2. **Refuses if settings were changed in the web UI** since the last deploy
   (section 7). Nothing is overwritten silently.
3. **Validates the commit with the FirstResponder version running on that host**,
   using the same image and the server's environment
   (`workflows check --require-secrets`). A version difference between CI and
   the server, or a secret the change needs but the server does not have yet,
   stops the deploy here, before anything restarts.
4. Checks the commit out and **restarts** FirstResponder. Settings are read at
   start-up; a restart takes a few seconds.
5. **Waits for FirstResponder to report it is running** (and, if you set
   `HEALTH_URL`, for the web/API health check). If it does not, it **checks
   the previous commit out again, restarts, and fails the job**.

**On AWS ECS (Fargate) instead of a host with SSH:**
[`deploy-ecs.yml`](../examples/config-as-code/github/workflows/deploy-ecs.yml)
builds FirstResponder at `FIRSTRESPONDER_REF`, bakes this repository's YAML
into an image on top ([`ecs/Dockerfile`](../examples/config-as-code/ecs/Dockerfile)),
runs `workflows check` and `workflows test` inside that exact image, pushes it
to ECR, and rolls the staging service, then (after approval) the production
service onto it, waiting until each is stable. AWS access is through GitHub's
OIDC, so no AWS keys are stored in GitHub; a task that fails to start is rolled
back by the ECS deployment circuit breaker. One-time AWS setup (RDS, Secrets
Manager, ECR, task definition, a one-task service, the deploy role) is in
[`ecs/README.md`](../examples/config-as-code/ecs/README.md). The baked-in
files are read-only in the container, which suits `managed_by.source: git`;
there is no server-side drift to check.

**What a restart affects.** Socket Mode reconnects on its own. Reminders that
are already scheduled live in Slack. The webhook queue, workflow history and
the overdue-update scheduler are kept in the database. A slash command typed
during those few seconds fails, and the person can simply run it again. A
workflow run that is in progress is cut short, and its run log shows it.
Deploy outside the peak of an active SEV1 if you can.

### 3.7 On GitLab instead of GitHub

Everything above the pipeline (the YAML, workflow tests, the deploy script,
the ECS image) is the same. The GitLab files are in
[`examples/config-as-code/`](../examples/config-as-code):

| GitHub | GitLab |
|---|---|
| `.github/workflows/validate.yml` | `validate`, `secret-scan` and `impact` jobs in [`gitlab-ci.yml`](../examples/config-as-code/gitlab-ci.yml) (copy to `.gitlab-ci.yml`) |
| Impact comment with `GITHUB_TOKEN` | [`ci/post_impact_note.py`](../examples/config-as-code/ci/post_impact_note.py) with `FIRSTRESPONDER_GITLAB_TOKEN`, a project access token (api scope, Reporter role); without it the impact is printed in the job log |
| `deploy.yml` / `deploy-ecs.yml` | `staging-ssh`/`production-ssh` or `build-ecs`/`staging-ecs`/`production-ecs`, chosen by the CI/CD variable `DEPLOY_TARGET` (`ssh` or `ecs`) |
| GitHub OIDC to AWS | GitLab `id_tokens` to AWS: trust policy in [`ecs/gitlab-deploy-role-trust.json`](../examples/config-as-code/ecs/gitlab-deploy-role-trust.json), same permissions |
| `.github/CODEOWNERS` | [`.gitlab/CODEOWNERS`](../examples/config-as-code/gitlab/CODEOWNERS), with sections |
| `.github/pull_request_template.md` | `.gitlab/merge_request_templates/Default.md` |
| Environment with required reviewers | `production-*` is a **manual** job that blocks the pipeline until someone runs it; with GitLab Premium also add **deployment approvals** to the protected `production` environment |

Set up in the GitLab project:

1. **Protect the default branch:** allowed to merge: Maintainers; allowed to
   push: No one. Under Merge requests, turn on **Pipelines must succeed** and
   (Premium) **Require approval from code owners**, with at least one approval.
2. **CI/CD variables**, protected and, for secrets, masked:
   `FIRSTRESPONDER_REPO_TOKEN` (if FirstResponder's repository is private),
   `FIRSTRESPONDER_GITLAB_TOKEN`, `DEPLOY_TARGET`, and the deploy variables
   listed at the top of `gitlab-ci.yml`, scoped to the `staging`,
   `production` (and, for ECS, `build`) environments. SSH keys and known
   hosts go in as **File** variables.
3. **Protected environments** `staging` and `production`: only the deploy
   group may deploy (Premium: add approval rules to `production`).
4. **Runners:** the ECS build uses Docker-in-Docker, so it needs a runner
   that allows privileged containers (GitLab.com's shared runners do).

The ECS jobs also confirm that the new task definition revision is the one
running after the service settles, so a circuit-breaker rollback fails the
job instead of passing silently.

## 4. Making a change

1. Create a branch and edit the YAML. The web UI's **Settings → Edit as YAML**
   and **Workflows → Dry run** are handy for drafting, but copy the result into
   your branch rather than saving it on the server.
2. Check it on your machine (optional; CI does the same), and add or update a
   scenario in `workflow-tests/` for any behaviour you changed:
   ```bash
   export FIRSTRESPONDER_CONFIG=$PWD/firstresponder.yaml PYTHONPATH=../FirstResponder
   python -m firstresponder workflows check
   python -m firstresponder workflows test
   ```
3. Open a pull request. Fill in the template: what changes for responders, and
   how you tested it.
4. CI reports the result on the pull request; code owners review.
5. Merge. Staging updates in about a minute. Try it in the test workspace.
6. Approve the `production` deployment in the pipeline.

### Examples

**A materiality assessment, end to end.** Three pieces, all YAML:

1. Fields and a custom form in `firstresponder.yaml` (`material`,
   `materiality_rationale`, and `forms: [{id: materiality, ...}]`).
2. [`request-materiality.yaml`](../examples/workflows/request-materiality.yaml)
   asks the Communications Lead to fill it in within 24 hours on SEV1
   security and data breach incidents.
3. [`material-escalation.yaml`](../examples/workflows/material-escalation.yaml)
   reacts to the answer: on `form.submitted` for that form with
   `material: "Yes"`, it messages the general counsel and the CISO, invites
   counsel to the channel, and gives the lead a disclosure task.

[`workflow-tests/materiality.yaml`](../examples/config-as-code/workflow-tests/materiality.yaml)
pins this down: who is asked, that "Yes" escalates, that "No" and other forms
do not. A change that breaks any of it fails CI.


**Invite the legal team to data breach incidents.**
```yaml
incident_types:
  data_breach:
    name: Data breach
    invite_users: [legal-oncall@example.com, U0123PRIVACY]
```

**Give every phishing incident a checklist.** Save this as
`workflows/phishing-checklist.yaml`:
```yaml
id: phishing-checklist
name: Phishing response checklist
triggers: [incident.declared]
when:
  rules:
    - {field: incident.type, is: phishing}
steps:
  - {action: incident.add_task, title: "Block the sender domain at the mail gateway", assignee: "{{ incident.lead }}", due_in_hours: 1}
  - {action: incident.add_task, title: "Reset passwords for users who entered credentials", due_in_hours: 4}
  - {action: incident.add_task, title: "Purge the lure from all mailboxes", due_in_hours: 8}
```

**Page the incident commander when a SEV1 update is overdue.** Name it
`workflows/int-sev1-overdue-page.yaml` so security engineering reviews it, and
add `PAGERDUTY_IC_KEY` to the server's secrets first:
```yaml
id: sev1-overdue-page
name: Page the IC when a SEV1 update is overdue
triggers: [incident.update_overdue]
when:
  rules: [{field: incident.severity, is: sev1}]
steps:
  - action: pagerduty.event
    routing_key_env: PAGERDUTY_IC_KEY
    summary: "{{ incident.identifier }} has had no update for {{ event.data.minutes_late }} minutes"
```

**Rename a severity.** Change `name` and keep `slug`. The slug is stored on
past incidents and used in workflows; removing or renaming a slug that is in
use is refused by the web UI, and workflows that name it fail validation.

## 5. Reviewing a change

Ask of every pull request:

- **Who is affected, and are they expecting it?** New invitees, new
  announcement channels, new people being paged.
- **Does anything leave the organization?** Look for `webhooks`,
  `http.request`, `pagerduty.event` and `jira.create_issue`, and check the
  destination and what incident data the templates send. Private incidents
  only go to webhooks with `include_private: true`.
- **Are secrets referenced, never included?** Only variable names such as
  `routing_key_env: PAGERDUTY_IC_KEY`.
- **Will it fire more than intended?** Check the triggers and `when` rules, and
  consider `once_per_incident: true` for anything that pages or opens tickets.
- **Is the new secret in place?** A webhook, SSO setting or integration whose
  environment variable is missing on the server stops the deploy before
  anything restarts.
- **Can you see it work?** Ask for a staging test, or a dry run against a
  similar incident:
  `python -m firstresponder workflows dry-run <id> --incident <n>` on the
  staging host.

## 6. Rolling back

- **Normal path:** revert the pull request (`git revert`), get it approved and
  merged. The pipeline deploys the previous state. This keeps history honest.
- **Urgent:** re-run the production deploy job of the last good commit from
  the pipeline's history, or on the server run
  `sudo firstresponder-deploy <last-good-sha>`. Then follow up with the revert
  so `main` matches production.
- The deploy script already rolls back by itself if FirstResponder does not
  come back healthy after a deploy.

## 7. Emergency changes and the web UI

**With `managed_by.source: git`** (recommended), the web console cannot change
`firstresponder.yaml` or the workflows: every settings page shows a "Managed
in git" banner and disabled controls, and the server refuses saves, deletes,
enable/disable and restores, whoever sends them. What stays editable, because
it is not in git: users and roles, API keys, and of course incidents. The
workflow editor keeps **Check** and **Dry run**, which are handy for trying a
change before opening the pull request. Emergency changes then go through an
expedited pull request (one approver from the CODEOWNERS team), so they are
still reviewed and recorded. Turning `managed_by` off is itself a change to
`firstresponder.yaml`, so it also needs a pull request.

**Without it** (`source: web`, the default), the web UI can still edit
settings. Saves there are validated, applied at once and recorded under
**Settings → Settings history** with who changed what. That is useful in an
emergency, but it bypasses review, so under this model:

- Limit the **admin** role to a few people as break-glass access. Responders
  and viewers cannot change settings.
- After an emergency edit, raise a pull request with the same change; the
  full text is in Settings history. Until that merges, the deploy script
  refuses to deploy and lists the files that differ, so the emergency change
  is never overwritten silently. To discard it on purpose, run the deploy once
  with `FORCE=1`. The server's version is stashed in the server's git checkout,
  and the text also stays in Settings history.
- Review **Settings → Audit log** for `web.post` entries on `/settings/...`
  as part of your regular access review.

## 8. Secrets

- Keep them in `.env` on the host, or inject them from your secret manager
  (Vault, AWS Secrets Manager, 1Password Connect) into that environment.
- A new `secret_env`, `routing_key_env`, `email_env`/`token_env` or
  `client_secret_env` needs its variable on the server **before** the change
  is deployed, then a restart. The deploy-time check
  (`workflows check --require-secrets`) lists any that are missing and stops.
- CI never needs FirstResponder secrets. It only needs the deploy key.

## 9. Upgrading FirstResponder

1. In a pull request, set `FIRSTRESPONDER_REF` in `validate.yml` to the new
   release. CI now validates your current YAML against it. Fix anything the
   release notes or the check flag.
2. Upgrade staging (pull or build the new image, `docker compose up -d`), then
   merge. The deploy to staging validates again with the new version.
3. Upgrade production the same way, then approve the production deploy.
   Database migrations run on their own at start-up; back up the database
   first. Read the version's upgrade notes in [CHANGELOG.md](../CHANGELOG.md).
4. On each host, `docker compose exec firstresponder python -m firstresponder doctor`
   confirms the settings, secrets, Slack tokens and database after the upgrade.

## 10. Troubleshooting

| Message | Meaning |
|---|---|
| `slash_command must be one lowercase word starting with /` | The setting is not of the form `/ir`. |
| `... .when.rules[0]: ['sev9'] are not valid for incident.severity; use slugs from firstresponder.yaml` | A workflow names a severity, type or status slug that is not defined. |
| `custom_fields.x.show_when.fields.y: must name a custom field defined above this one` | Field order matters: move the controlling field up. |
| `two workflows have the id 'x'` | Workflow IDs must be unique across all files. |
| `Templates refer to things that do not exist: ... has no attribute 'nmae'` | A misspelled variable. If a value only exists for some triggers, guard it: `{{ event.data.to \| default('') }}`. |
| `FAIL <scenario> - x ran, but the scenario does not expect it` | A change made a workflow fire where it did not before. Fix the condition, or update the scenario if the new behaviour is intended. |
| `there is no workflow 'x' (renamed or removed?)` | A scenario refers to a workflow ID that no longer exists. |
| `Missing environment variables ... PD_KEY (used by workflow page)` (deploy) | The change refers to a secret the server does not have. Add it to the server's environment and restart, then deploy again. |
| Deploy stops with "Settings were changed on the server" | Someone saved in the web UI. See section 7, and consider `managed_by.source: git`. |
| "Managed in git: settings and workflows change through a pull request" | Expected with `managed_by.source: git`: change them through a pull request. |
| Deploy rolled back: "did not report it was running" | FirstResponder failed to start with the new settings. The job log includes the service log. Most often a missing secret or a Slack app change (for example a new slash command that is not in the Slack app yet). |

## 11. Current limitations

- **Read-only mode needs a deploy to switch on.** `managed_by.source: git`
  takes effect once the change is deployed; until then the deploy script's
  drift check is what catches edits in the web UI.
- **Settings apply on restart.** A pipeline deploy restarts the service (a few
  seconds), because FirstResponder does not watch its files for changes.
- **Tests cover behaviour inside FirstResponder.** Workflow tests check which
  workflows run and what their steps contain; they cannot tell whether a Slack
  user ID exists or a Jira project accepts the issue. Staging, and the run log
  of each workflow, cover that.
