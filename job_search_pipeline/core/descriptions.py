"""Whether a posting's description was fetched: the `jd_status` field Stage 2 writes and every later stage reads.

The description fields hold only the posting's own text. Why there is none is in `jd_detail`. Rows saved before
`jd_status` existed held a marker ("Posting expired (HTTP 404)", "Error: ...") in place of the text instead, and
those are still understood.
"""
from typing import NamedTuple

from job_search_pipeline.core.types import Job

OK = "ok"
EXPIRED = "expired"
FAILED = "failed"

_OLD_MARKERS = (("posting expired", EXPIRED), ("error: ", FAILED), ("no description extracted", FAILED))


class Description(NamedTuple):
    """What fetching one description came to: its text, or why there is none, the day the employer posted the role
    when the same reply says, and the places it is posted in when the reply lists them ('' otherwise)."""
    text: str = ""
    status: str = OK
    detail: str = ""
    posted: str = ""
    locations: str = ""


def expired(detail: str) -> Description:
    return Description("", EXPIRED, detail)


def failed(detail: str) -> Description:
    return Description("", FAILED, detail)


def description_of(job: Job) -> Description:
    """The saved description of `job`, reading the markers of older rows as a status."""
    text = job.get("description_full") or job.get("description_ai") or ""
    if status := job.get("jd_status"):
        return Description(text, status, job.get("jd_detail") or "")
    marker = job.get("description_ai") or text
    for prefix, kind in _OLD_MARKERS:
        if marker.lower().startswith(prefix):
            return Description("", kind, marker)
    return Description(text) if text else failed("no description")
