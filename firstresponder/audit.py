"""The access audit log: sign-ins (and failures), incident views and exports,
changes made in the web UI, user and key management, and every API call.

Entries go to the database (Settings → Audit log, CSV export) and, if
audit.file is set, are also appended to that file as JSON lines for a SIEM.
Recording never breaks the request it describes."""

from __future__ import annotations

import json
import logging
import threading
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

log = logging.getLogger(__name__)


class Audit:
    def __init__(self, repo, *, file: Path | None = None, clock: Callable[[], datetime] | None = None,
                 log_views: bool = True):
        self.repo = repo
        self.file = Path(file) if file else None
        self.log_views = log_views
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self._lock = threading.Lock()

    def record(self, actor: str, action: str, target: str = "", *, ip: str = "", outcome: str = "ok",
               detail: dict | None = None) -> None:
        if action.endswith(".view") and not self.log_views:
            return
        at = self.clock()
        try:
            self.repo.add_audit(at=at, actor=actor or "anonymous", action=action, target=target, ip=ip,
                                outcome=outcome, detail=detail)
        except Exception:
            log.exception("Could not write the audit log entry %s %s", actor, action)
        if self.file is None:
            return
        line = json.dumps({"at": at.astimezone(timezone.utc).isoformat().replace("+00:00", "Z"), "actor": actor,
                           "action": action, "target": target, "ip": ip, "outcome": outcome,
                           "detail": detail or {}}, separators=(",", ":"), sort_keys=True, default=str)
        try:
            with self._lock, open(self.file, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(line + "\n")
        except OSError:
            log.exception("Could not append to the audit file %s", self.file)


class NullAudit(Audit):
    def __init__(self):  # noqa: D401 - nothing to set up
        self.file, self.log_views = None, False

    def record(self, *args, **kwargs) -> None:
        return None
