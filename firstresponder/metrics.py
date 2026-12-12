"""Incident metrics, computed from the database for a period.

Pure functions over incidents, tasks and retrospectives, so the web page, the
CSV export and the API all report the same numbers. Durations are seconds.
Medians and 90th percentiles rather than means: one long incident should not
make a quarter look worse than it was.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

PERIODS = (30, 90, 180, 365)


def percentile(values: list[float], pct: float) -> float | None:
    """Nearest-rank percentile; None for no values."""
    if not values:
        return None
    ordered = sorted(values)
    rank = max(1, -(-len(ordered) * pct // 100))   # ceil
    return ordered[int(rank) - 1]


def median(values: list[float]) -> float | None:
    if not values:
        return None
    ordered = sorted(values)
    mid = len(ordered) // 2
    return ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) / 2


def _secs(a: datetime, b: datetime) -> float:
    return max(0.0, (b - a).total_seconds())


def _rate(part: int, whole: int) -> int | None:
    return round(100 * part / whole) if whole else None


@dataclass
class Inputs:
    incidents: list                     # incidents the viewer may see (all of them, any date)
    tasks: list                         # tasks of those incidents
    retros: list                        # retrospectives of those incidents
    first_update: dict = field(default_factory=dict)      # incident id -> first update time
    overdue: set = field(default_factory=set)              # incident ids whose update was ever overdue


def compute(data: Inputs, *, now: datetime, days: int, config, type_slug: str = "", severity: str = "") -> dict:
    tz = ZoneInfo(config.timezone)
    start = now - timedelta(days=days)
    prev_start = start - timedelta(days=days)

    def keep(i) -> bool:
        return (not getattr(i, "is_drill", False) and (not type_slug or i.type_slug == type_slug)
                and (not severity or i.severity_slug == severity))

    scoped = [i for i in data.incidents if keep(i)]
    period = [i for i in scoped if start <= i.created_at <= now]
    previous = [i for i in scoped if prev_start <= i.created_at < start]
    ids = {i.id for i in period}
    resolved = [i for i in period if i.resolved_at]
    ttr = [_secs(i.created_at, i.resolved_at) for i in resolved]
    ttfu = [_secs(i.created_at, data.first_update[i.id]) for i in period if i.id in data.first_update]
    tasks = [t for t in data.tasks if t.incident_id in ids]
    done = [t for t in tasks if t.done_at]
    open_tasks = [t for t in tasks if not t.done_at]
    overdue_tasks = [t for t in open_tasks if t.due_at and t.due_at < now]
    retros = {r.incident_id: r for r in data.retros if r.incident_id in ids}
    complete = [r for r in retros.values() if r.status == "complete"]
    skipped = [r for r in retros.values() if r.status == "skipped"]
    retro_lag = [_secs(i.resolved_at, retros[i.id].closed_at) for i in resolved
                 if i.id in retros and retros[i.id].status == "complete" and retros[i.id].closed_at]
    open_now = [i for i in scoped if i.is_open]

    headline = {
        "declared": len(period),
        "declared_previous": len(previous),
        "declared_change": len(period) - len(previous),
        "resolved": len(resolved),
        "open_now": len(open_now),
        "oldest_open": max((_secs(i.created_at, now) for i in open_now), default=None),
        "ttr_median": median(ttr),
        "ttr_p90": percentile(ttr, 90),
        "ttfu_median": median(ttfu),
        "update_overdue_rate": _rate(sum(1 for i in period if i.id in data.overdue), len(period)),
        "tasks": len(tasks),
        "tasks_done_rate": _rate(len(done), len(tasks)),
        "tasks_open": len(open_tasks),
        "tasks_overdue": len(overdue_tasks),
        "task_close_median": median([_secs(t.created_at, t.done_at) for t in done]),
        "retro_rate": _rate(len(complete), len(resolved)),
        "retros_skipped": len(skipped),
        "retro_lag_median": median(retro_lag),
    }

    # ---- series: per week for up to 90 days, per month beyond ---------------------------------
    local_now = now.astimezone(tz).date()
    buckets: list[tuple[date, date, str]] = []
    if days <= 90:
        first = (start.astimezone(tz).date())
        first -= timedelta(days=first.weekday())
        while first <= local_now:
            buckets.append((first, first + timedelta(days=7), first.strftime("%b %d")))
            first += timedelta(days=7)
        unit = "week"
    else:
        first = start.astimezone(tz).date().replace(day=1)
        while first <= local_now:
            nxt = (first.replace(day=28) + timedelta(days=4)).replace(day=1)
            buckets.append((first, nxt, first.strftime("%b %Y" if first.month == 1 else "%b")))
            first = nxt
        unit = "month"
    series = []
    for lo, hi, label in buckets:
        rows = [i for i in period if lo <= i.created_at.astimezone(tz).date() < hi]
        bucket_ttr = [_secs(i.created_at, i.resolved_at) for i in rows if i.resolved_at]
        series.append({"label": label, "start": lo.isoformat(), "count": len(rows),
                       "ttr_median": median(bucket_ttr), "resolved": len(bucket_ttr)})

    # ---- breakdowns ------------------------------------------------------------------------------
    def row(group: list) -> dict:
        g_ids = {i.id for i in group}
        g_resolved = [i for i in group if i.resolved_at]
        g_ttr = [_secs(i.created_at, i.resolved_at) for i in g_resolved]
        g_tasks = [t for t in tasks if t.incident_id in g_ids]
        g_complete = [r for r in complete if r.incident_id in g_ids]
        return {"count": len(group), "share": _rate(len(group), len(period)) or 0,
                "ttr_median": median(g_ttr), "ttr_p90": percentile(g_ttr, 90),
                "ttfu_median": median([_secs(i.created_at, data.first_update[i.id]) for i in group
                                       if i.id in data.first_update]),
                "tasks_done_rate": _rate(sum(1 for t in g_tasks if t.done_at), len(g_tasks)),
                "retro_rate": _rate(len(g_complete), len(g_resolved))}

    by_severity = [{"slug": s.slug, "name": s.name, "rank": n, **row([i for i in period if i.severity_slug == s.slug])}
                   for n, s in enumerate(config.severities)]
    known_types = {t.slug: t.name for t in config.incident_types}
    type_slugs = list(known_types) + sorted({i.type_slug for i in period} - set(known_types))
    by_type = [{"slug": t, "name": known_types.get(t, t), **row([i for i in period if i.type_slug == t])}
               for t in type_slugs]
    by_type = sorted([r for r in by_type if r["count"]], key=lambda r: -r["count"])

    # ---- runbooks -------------------------------------------------------------------------------------
    names = {r.id: r.title for r in getattr(config, "runbooks", ())}
    runbooks = []
    for rb_id in sorted({t.runbook for t in tasks if getattr(t, "runbook", None)}):
        steps = [t for t in tasks if t.runbook == rb_id]
        steps_done = [t for t in steps if t.done_at]
        runbooks.append({"id": rb_id, "title": names.get(rb_id, rb_id),
                         "incidents": len({t.incident_id for t in steps}), "steps": len(steps),
                         "done_rate": _rate(len(steps_done), len(steps)),
                         "step_median": median([_secs(t.created_at, t.done_at) for t in steps_done]),
                         "overdue": sum(1 for t in steps if not t.done_at and t.due_at and t.due_at < now)})

    return {"days": days, "start": start, "end": now, "unit": unit, "headline": headline, "series": series,
            "by_severity": by_severity, "by_type": by_type, "runbooks": runbooks,
            "filters": {"type": type_slug, "severity": severity}}


def incident_rows(data: Inputs, *, now: datetime, days: int, config, type_slug: str = "", severity: str = ""):
    """One row per incident in the period, for the CSV export."""
    start = now - timedelta(days=days)
    retros = {r.incident_id: r for r in data.retros}
    tasks: dict[int, list] = {}
    for t in data.tasks:
        tasks.setdefault(t.incident_id, []).append(t)
    for i in sorted(data.incidents, key=lambda i: (i.created_at, i.id)):
        if not start <= i.created_at <= now or getattr(i, "is_drill", False):
            continue
        if (type_slug and i.type_slug != type_slug) or (severity and i.severity_slug != severity):
            continue
        ts = tasks.get(i.id, [])
        yield {
            "incident": f"{config.identifier_prefix}-{i.id}",
            "type": i.type_slug, "severity": i.severity_slug, "status": i.status_slug,
            "declared_at": i.created_at.astimezone(timezone.utc).isoformat(),
            "resolved_at": i.resolved_at.astimezone(timezone.utc).isoformat() if i.resolved_at else "",
            "time_to_resolve_minutes": round(_secs(i.created_at, i.resolved_at) / 60) if i.resolved_at else "",
            "time_to_first_update_minutes": round(_secs(i.created_at, data.first_update[i.id]) / 60)
            if i.id in data.first_update else "",
            "update_ever_overdue": "yes" if i.id in data.overdue else "no",
            "tasks": len(ts), "tasks_done": sum(1 for t in ts if t.done_at),
            "runbooks": " ".join(sorted({t.runbook for t in ts if getattr(t, "runbook", None)})),
            "retrospective": retros[i.id].status if i.id in retros else "",
        }


def as_json(result: dict) -> dict:
    """compute()'s result with datetimes as ISO strings (for the API)."""
    out = dict(result)
    out["start"] = result["start"].astimezone(timezone.utc).isoformat()
    out["end"] = result["end"].astimezone(timezone.utc).isoformat()
    return out
