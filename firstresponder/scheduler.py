"""Time-based automation, checked every 30 seconds while running:

- incident.update_overdue: published once per missed update, when the next
  update is update_overdue_minutes late (and a note is posted in the channel);
- scheduled workflows (triggers: [schedule]): every N minutes while an
  incident is open, or once N minutes after it was declared or last updated.
  The scheduler only queues the run; the workflow workers execute it.

Everything it decides is based on the database (workflow runs and events),
so a restart neither repeats nor skips anything."""

from __future__ import annotations

import logging
import threading
from datetime import datetime, timedelta, timezone
from typing import Callable

from . import events
from .workflows import SCHEDULE

log = logging.getLogger(__name__)


class Scheduler:
    def __init__(self, service, engine=None, clock: Callable[[], datetime] | None = None, interval: float = 30.0):
        self.service = service
        self.engine = engine
        self.clock = clock or (lambda: datetime.now(timezone.utc))
        self.interval = interval
        self._stop = threading.Event()

    @property
    def repo(self):
        return self.service.repo

    def tick(self) -> dict:
        """One pass. Returns what it did, for tests and logs."""
        now = self.clock()
        did = {"overdue": [], "runs": []}
        grace = timedelta(minutes=self.service.config.update_overdue_minutes)
        scheduled = [w for w in (self.engine.workflows if self.engine else ())
                     if w.enabled and SCHEDULE in w.triggers and w.schedule]
        for inc in self.repo.open_incidents():
            try:
                if inc.next_update_at and now >= inc.next_update_at + grace \
                        and not self.repo.has_event(inc.id, events.UPDATE_OVERDUE, since=inc.next_update_at):
                    self.service.mark_update_overdue(inc.id)
                    did["overdue"].append(inc.id)
                for wf in scheduled:
                    if self.due(wf, inc, now) and self.engine.run_scheduled(wf, inc.id):
                        did["runs"].append((wf.id, inc.id))
            except Exception:
                log.exception("Scheduler failed for incident %s", inc.id)
        if getattr(self.service, "retros", None) is not None:
            did["retros"] = self.service.retros.tick()
        if getattr(self.service, "forms", None) is not None:
            did["form_reminders"] = self.service.forms.tick()
        return did

    def due(self, wf, inc, now: datetime) -> bool:
        sched = wf.schedule
        anchor = inc.created_at
        if sched.since == "last_update":
            last_update = self.repo.latest_event(inc.id, "update")
            if last_update is not None:
                anchor = last_update.at
        last = self.repo.last_run(wf.id, inc.id)
        last_at = last.started_at if last else None
        if sched.every_minutes:
            start = max(anchor, last_at) if last_at else anchor
            return now >= start + timedelta(minutes=sched.every_minutes)
        if last_at and last_at >= anchor:
            return False  # already ran since the anchor
        return now >= anchor + timedelta(minutes=sched.after_minutes)

    def run_forever(self) -> None:
        while not self._stop.is_set():
            try:
                self.tick()
            except Exception:
                log.exception("Scheduler pass failed")
            self._stop.wait(self.interval)

    def start(self) -> threading.Thread:
        thread = threading.Thread(target=self.run_forever, name="scheduler", daemon=True)
        thread.start()
        return thread

    def stop(self) -> None:
        self._stop.set()
