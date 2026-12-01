"""Incident channel names: ir-<date>-<incident type>-<incident name>.

Slack channel names are lowercase, at most 80 characters, and may only hold
letters, numbers, hyphens and underscores."""

from __future__ import annotations

import re
from datetime import date

MAX_LEN = 80
_NOT_ALLOWED = re.compile(r"[^a-z0-9]+")


def slugify(text: str | None) -> str:
    return _NOT_ALLOWED.sub("-", (text or "").lower()).strip("-")


def _trim(name: str, limit: int) -> str:
    return name[:limit].rstrip("-")


def channel_name(
    prefix: str,
    day: date,
    type_slug: str | None,
    incident_name: str | None,
    date_format: str = "%Y-%m-%d",
) -> str:
    parts = [
        slugify(prefix) or "ir",
        slugify(day.strftime(date_format)),
        slugify(type_slug) or "incident",
        slugify(incident_name),
    ]
    return _trim("-".join(p for p in parts if p), MAX_LEN)


def numbered(name: str, n: int) -> str:
    """The name with -n on the end, still within Slack's length limit."""
    suffix = f"-{n}"
    return _trim(name, MAX_LEN - len(suffix)) + suffix
