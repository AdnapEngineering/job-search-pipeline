"""When an employer posted a role, and how long it has been open.

`first_seen` is when a source (or this pipeline) first noticed the role, which can be months after it was posted.
`posted` is the employer's own date, and is left out when no source gives one: a role is never shown as posted on the
day it was found.
"""
from datetime import UTC, datetime
from typing import Any

from job_search_pipeline.core.types import Job

LONG_OPEN_DAYS = 30


def iso_day(value: Any) -> str:
    """The YYYY-MM-DD day of a job board's date (an ISO string, or Lever's milliseconds), or '' when it isn't one."""
    try:
        day = (datetime.fromtimestamp(value / 1000, UTC) if isinstance(value, (int, float)) and not isinstance(value, bool)
               else datetime.fromisoformat(str(value).strip()))
    except (ValueError, OverflowError, OSError):
        return ""
    return day.date().isoformat() if day.year >= 2000 else ""  # boards fill a missing date with 1970 or 0001


def earliest(*days: str | None) -> str:
    """The earliest of some YYYY-MM-DD days, leaving out the missing ones ('' when all are)."""
    return min((d[:10] for d in days if d), default="")


def posted_on(job: Job) -> str:
    """The day `job` was posted, or '' when no source gave a date. Some boards move their date forward when a posting
    is refreshed, so a role seen earlier than that was posted by the day it was seen."""
    return earliest(job.get("posted"), job.get("first_seen")) if job.get("posted") else ""


def days_open(posted: str | None, now: str) -> int | None:
    """Whole days from `posted` to `now` (both ISO), or None when the posting date isn't known."""
    start, end = iso_day(posted), iso_day(now)
    if not start or not end:
        return None
    return max(0, (datetime.fromisoformat(end) - datetime.fromisoformat(start)).days)


def age_text(days: int) -> str:
    """'today', 'yesterday' or '12 days ago'."""
    return {0: "today", 1: "yesterday"}.get(days, f"{days} days ago")


def long_open_text(days: int | None) -> str:
    """'3 months' or '2 years' for a role open LONG_OPEN_DAYS or more, else ''."""
    if days is None or days < LONG_OPEN_DAYS:
        return ""
    n, unit = (days // 365, "year") if days >= 365 else (days // 30, "month")
    return f"{n} {unit}{'' if n == 1 else 's'}"
