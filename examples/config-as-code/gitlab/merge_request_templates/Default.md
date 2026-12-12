## What changes for responders
<!-- e.g. "Data breach incidents now invite legal-oncall@ and get a 4-step checklist." -->

## Why

## How I tested it
- [ ] The pipeline passes (lint, validation, workflow tests, secret scan)
- [ ] Tried in the staging workspace, or ran `workflows dry-run` against a similar incident on staging

## Reviewer checklist
- [ ] Anyone newly invited, paged or messaged expects it
- [ ] Nothing new leaves the organization (webhooks, `http.request`, PagerDuty, Jira), or the destination and the data sent are approved
- [ ] Secrets are referenced by variable name only, and any new variable is already set on staging and production
- [ ] Triggers and `when` rules cannot fire more than intended (`once_per_incident` for paging and tickets)
- [ ] Severity, status and type slugs that past incidents use are unchanged
