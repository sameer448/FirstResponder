# Security

FirstResponder holds sensitive incident data and runs automation that can page
people and call other systems, so we take security reports seriously.

## Reporting a vulnerability

**Do not open a public issue.** Report it privately through GitHub: the
repository's **Security** tab → **Report a vulnerability**. Include:

- the version (`python -m firstresponder --help` shows the commands; the
  version is in `firstresponder/__init__.py`, and in the image tag);
- what an attacker can do, and what they need first (an API key, a web UI
  role, the ability to send alerts, a Slack account in the workspace…);
- steps or a proof of concept against a test workspace, never someone
  else's systems.

We aim to acknowledge reports within 3 working days and to agree a fix and
disclosure date with you. Please give us a reasonable time to release a fix
before disclosing.

## Supported versions

Security fixes go into the latest minor release (`0.x`). Before 1.0, upgrade
to the latest release to get them; [CHANGELOG.md](CHANGELOG.md) has the
upgrade notes.

## What FirstResponder is designed to protect

These are the security properties we treat as bugs if they fail:

- **Secrets stay put.** Workflow steps can send a secret only through a
  `connection` that lists it, and never FirstResponder's own secrets (Slack
  tokens, the database address, the AI key, the SSO and webhook secrets).
- **No internal destinations.** Workflow calls and webhooks cannot reach
  private, loopback, link-local or cloud metadata addresses unless a
  connection or webhook opts in with `allow_private_network`.
- **Untrusted input stays data.** Alert payloads, incident text and Slack
  messages never become Slack markup, mentions or links unless a template
  filter makes them so. Templates run in a sandbox without access to the
  environment.
- **Access control.** Web UI roles (viewer, responder, admin), API key
  scopes (read, write, private incidents), and private incidents hidden from
  everyone who is not involved (except admins).
- **Sign-in.** Passwords hashed with scrypt, sessions with CSRF tokens, a
  strict Content-Security-Policy. SSO ID token signatures are verified
  against the provider's published keys.
- **AI is off by default.** When on, data is redacted before it is sent and
  the model has no tools.

## Known limits

[docs/implementation-review.md](docs/implementation-review.md) lists them. In
short:

- admins can read every incident;
- AI redaction is pattern-based;
- outbound calls do not support an egress proxy yet.

Anyone with access to the server, its environment or its database can read
everything; protect those as you would any system holding incident data.
