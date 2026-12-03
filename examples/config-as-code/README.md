# Config-as-code starter files

Copy these into your FirstResponder **config repository** (see
[docs/config-as-code.md](../../docs/config-as-code.md) for the full guide):

| File here | Goes to |
|---|---|
| `github/workflows/validate.yml` | `.github/workflows/validate.yml` |
| `github/workflows/deploy.yml` | `.github/workflows/deploy.yml` |
| `github/CODEOWNERS` | `.github/CODEOWNERS` |
| `github/pull_request_template.md` | `.github/pull_request_template.md` |
| `yamllint.yml` | `.yamllint.yml` |
| `gitignore` | `.gitignore` |
| `ops/firstresponder-deploy.sh` | `ops/firstresponder-deploy.sh`, and installed on each host as `/usr/local/bin/firstresponder-deploy` |
| `workflow-tests/*.yaml` | `workflow-tests/` (scenarios for the example workflows; adapt them to yours) |

Replace `your-org` and the team names, and set `FIRSTRESPONDER_REF` to the
version you run.
