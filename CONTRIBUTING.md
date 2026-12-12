# Contributing to FirstResponder

Thanks for helping. Bug reports, fixes, starter-pack improvements, runbooks,
integrations and documentation are all welcome.

## Before you start

- **Bugs and ideas:** open an issue first for anything bigger than a small
  fix, so we can agree on the approach.
- **Security issues:** never in a public issue. See [SECURITY.md](SECURITY.md).
- **How it works:** [docs/architecture.md](docs/architecture.md) describes
  every module.

## Set up

```
py -3.12 -m venv .venv                       # python3.12 -m venv .venv on macOS/Linux
.venv\Scripts\python -m pip install -r requirements.txt
.venv\Scripts\python -m unittest             # from the repository root
```

To try it against Slack, create a test workspace and run
`python -m firstresponder setup`. Never use a real company workspace for
development.

## Rules for changes

- **Tests with every change.** Tests never call Slack, an API or a model:
  use the fakes in `tests/fakes.py` or a local server, and never read a real
  `.env`. A test that calls `__main__.main()` must patch `load_dotenv` and
  set `FIRSTRESPONDER_CONFIG` and `DATABASE_URL` to a temporary folder.
- **Database changes need a migration** in
  `firstresponder/migrations/versions/`: copy the newest file and bump
  `revision` and `down_revision`. `tests/test_platform.py` fails if the
  migrations and the models disagree, and CI runs them on PostgreSQL too.
- **Settings are validated strictly.** A new key needs its type, default and
  cross-references checked in `config.py`, an example in
  `firstresponder.example.yaml`, and a line in the README.
- **Workflow actions** declare whether they are safe to repeat
  (`repeat_safe`). Secrets are named by environment variable (`*_env`) and
  can leave only through a connection. Outbound HTTP goes through
  `outbound.guarded_session()`.
- **Untrusted text** (alert payloads, incident names, Slack messages) is
  escaped before it reaches Slack, and never controls where a request goes.
- **No inline scripts or styles** in the web UI: the Content-Security-Policy
  forbids them.
- **Docs:** update the README, [CHANGELOG.md](CHANGELOG.md) (under
  "Unreleased") and, for internals, `docs/architecture.md`.
- **No real data:** no real secrets, customer data, people or hosts in code,
  tests or examples. Use `example.com` addresses and made-up IDs.

## Pull requests

- Keep each pull request to one change, with tests, and describe what
  changed and how you tested it.
- CI runs the tests on SQLite and PostgreSQL and checks the Docker image;
  all of it must pass.
- Contributions are licensed under the project's
  [Apache License 2.0](LICENSE).

## Releases

Maintainers tag `vX.Y.Z` on `main` after moving the "Unreleased" changelog
section under the version. CI then publishes `ghcr.io/<owner>/firstresponder`.
