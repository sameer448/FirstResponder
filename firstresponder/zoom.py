"""Create a Zoom meeting to use as the incident bridge, through a Zoom
Server-to-Server OAuth app (scope: meeting:write:meeting or meeting:write:admin)."""

from __future__ import annotations

import time
from urllib.parse import quote

TOKEN_URL = "https://zoom.us/oauth/token"
API_URL = "https://api.zoom.us/v2"


class ZoomError(Exception):
    pass


class ZoomClient:
    def __init__(self, account_id, client_id, client_secret, *, session=None, clock=time.time, timeout=10.0):
        if session is None:
            import requests

            session = requests.Session()
        self.account_id = account_id
        self.client_id = client_id
        self.client_secret = client_secret
        self.session = session
        self.clock = clock
        self.timeout = timeout
        self._token: str | None = None
        self._expires_at = 0.0

    def _access_token(self) -> str:
        if self._token and self.clock() < self._expires_at - 60:
            return self._token
        resp = self.session.request(
            "POST",
            TOKEN_URL,
            params={"grant_type": "account_credentials", "account_id": self.account_id},
            auth=(self.client_id, self.client_secret),
            timeout=self.timeout,
        )
        if resp.status_code != 200:
            raise ZoomError(f"Zoom token request failed with HTTP {resp.status_code}")
        body = resp.json()
        self._token = body["access_token"]
        self._expires_at = self.clock() + int(body.get("expires_in", 3600))
        return self._token

    def create_meeting(self, topic: str, user: str = "me") -> dict:
        """A recurring meeting with no fixed time, so the bridge stays usable for
        the whole incident. Returns {id, join_url}."""
        resp = self.session.request(
            "POST",
            f"{API_URL}/users/{quote(user, safe='@')}/meetings",
            headers={"Authorization": f"Bearer {self._access_token()}"},
            json={
                "topic": topic[:200],
                "type": 3,
                "settings": {"join_before_host": True, "waiting_room": False},
            },
            timeout=self.timeout,
        )
        if resp.status_code != 201:
            raise ZoomError(f"Zoom meeting request failed with HTTP {resp.status_code}")
        body = resp.json()
        return {"id": body["id"], "join_url": body["join_url"]}
