"""Fakes for Slack and Zoom. Tests never touch the network."""

from __future__ import annotations

from datetime import datetime, timezone

NOW = datetime(2026, 12, 2, 15, 0, tzinfo=timezone.utc)


class SlackErr(Exception):
    """Shaped like slack_sdk.errors.SlackApiError: .response["error"]."""

    def __init__(self, code: str):
        super().__init__(code)
        self.response = {"ok": False, "error": code}


class FakeSlack:
    def __init__(self, *, errors: dict | None = None, invite_errors=None):
        self.errors = {k: list(v) for k, v in (errors or {}).items()}
        self.invite_errors = invite_errors or []
        self.calls: list[tuple[str, dict]] = []
        self._n = 0

    def _record(self, method: str, kw: dict):
        self.calls.append((method, kw))
        queue = self.errors.get(method)
        if queue:
            raise queue.pop(0)

    def called(self, method: str) -> list[dict]:
        return [kw for m, kw in self.calls if m == method]

    def posts_to(self, channel: str) -> list[dict]:
        return [kw for kw in self.called("chat_postMessage") if kw["channel"] == channel]

    def conversations_create(self, **kw):
        self._record("conversations_create", kw)
        made = len(self.called("conversations_create"))  # includes failed attempts; ids only need to be unique
        channel_id = "C0INCIDENT" if made == 1 else f"C0INCIDENT{made}"
        return {"channel": {"id": channel_id, "name": kw["name"], "is_private": kw.get("is_private")}}

    def conversations_invite(self, **kw):
        self._record("conversations_invite", kw)
        return {"ok": True, "errors": self.invite_errors} if self.invite_errors else {"ok": True}

    def users_lookupByEmail(self, **kw):
        self._record("users_lookupByEmail", kw)
        if kw["email"] == "lead@example.com":
            return {"user": {"id": "U0LEADMAIL"}}
        raise SlackErr("users_not_found")

    def usergroups_list(self, **kw):
        self._record("usergroups_list", kw)
        return {"usergroups": [{"id": "S0SECOPS1", "handle": "secops-oncall"}]}

    def usergroups_users_list(self, **kw):
        self._record("usergroups_users_list", kw)
        return {"users": ["U0SEC1", "U0SEC2", "U0BOT"]}

    def bookmarks_add(self, **kw):
        self._record("bookmarks_add", kw)
        return {"ok": True}

    def chat_postMessage(self, **kw):
        self._record("chat_postMessage", kw)
        self._n += 1
        return {"ok": True, "ts": f"1700000000.{self._n:06d}"}

    def chat_update(self, **kw):
        self._record("chat_update", kw)
        return {"ok": True}

    def chat_postEphemeral(self, **kw):
        self._record("chat_postEphemeral", kw)
        return {"ok": True}

    def pins_add(self, **kw):
        self._record("pins_add", kw)
        return {"ok": True}

    def chat_scheduleMessage(self, **kw):
        self._record("chat_scheduleMessage", kw)
        self._n += 1
        return {"ok": True, "scheduled_message_id": f"Q{self._n}"}

    def chat_deleteScheduledMessage(self, **kw):
        self._record("chat_deleteScheduledMessage", kw)
        return {"ok": True}

    def conversations_setTopic(self, **kw):
        self._record("conversations_setTopic", kw)
        return {"ok": True}

    def conversations_setPurpose(self, **kw):
        self._record("conversations_setPurpose", kw)
        return {"ok": True}

    def views_update(self, **kw):
        self._record("views_update", kw)
        return {"ok": True}

    def views_open(self, **kw):
        self._record("views_open", kw)
        return {"ok": True}


class FakeZoom:
    def __init__(self, error: Exception | None = None):
        self.topics: list[str] = []
        self.error = error

    def create_meeting(self, topic, user="me"):
        self.topics.append(topic)
        if self.error:
            raise self.error
        return {"id": 1, "join_url": "https://zoom.us/j/1?pwd=x"}
