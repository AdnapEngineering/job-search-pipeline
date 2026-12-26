"""The person's own application tracker, a Notion database with one row per application (read only).

A tracker keeps only the current stage, so a rejection after an interview looks like one without. Every run
therefore notes the furthest interview stage each row has been seen at (`data/tracker_stages.json`), and
`job-search outcomes` counts by that.
"""
import os
from datetime import UTC, datetime

from job_search_pipeline.core.config import CFG, atomic_write_json, get_path, load_state
from job_search_pipeline.core.defaults import DEFAULTS
from job_search_pipeline.core.locks import state_lock
from job_search_pipeline.core.posting_age import days_open
from job_search_pipeline.outputs.notion import notion_headers, notion_post

_CFG = CFG["outcomes"]
TRACKER_DB_ID = _CFG["tracker_database_id"] or ""
PROPERTIES = {**DEFAULTS["outcomes"]["properties"], **(_CFG["properties"] or {})}
INTERVIEW_STAGES = list(_CFG["interview_stages"])  # in the order an application goes through them
REJECTED_STAGES = set(_CFG["rejected_stages"])
NO_REPLY_STAGES = set(_CFG["no_reply_stages"])
IGNORED_STAGES = set(_CFG["ignored_stages"])
NO_REPLY_DAYS = int(_CFG["no_reply_days"])
STAGES_PATH = os.path.join(os.path.dirname(get_path("source_stats")), "tracker_stages.json")
MAX_PAGES = 50  # 5,000 rows

APPLIED_STAGE = "Applied"  # sent, no answer yet: in none of the stage lists above

INTERVIEW, REJECTED, NO_REPLY, WAITING = "interview", "rejected", "no reply", "waiting"


class TrackerError(Exception):
    """The tracker can't be read, with what to do about it."""


def database_schema():
    """The `properties` of a new tracker (what `job-search notion-setup --tracker` creates), from the names and stages
    `outcomes` in config.json uses, so the report can read it as it is."""
    def select(names):
        return {"select": {"options": [{"name": n} for n in dict.fromkeys(names)]}}
    unsent, *withdrawn = _CFG["ignored_stages"] or [APPLIED_STAGE]  # "To apply" goes first, "Withdrawn" last
    stages = [unsent, APPLIED_STAGE, *INTERVIEW_STAGES, *_CFG["rejected_stages"], *_CFG["no_reply_stages"], *withdrawn]
    kinds = {"company": {"title": {}}, "role": {"rich_text": {}}, "stage": select(stages),
             "source": select([*_CFG["cold_sources"], "Recruiter"]), "applied_on": {"date": {}}, "referral": {"checkbox": {}}}
    return {PROPERTIES[key]: spec for key, spec in kinds.items()}


def _value(prop):
    """A Notion property as text (or a bool for a checkbox), whatever its type."""
    kind = (prop or {}).get("type")
    value = (prop or {}).get(kind)
    if kind in ("title", "rich_text"):
        return "".join(t.get("plain_text") or "" for t in value or []).strip()
    if kind in ("select", "status"):
        return (value or {}).get("name") or ""
    if kind == "date":
        return ((value or {}).get("start") or "")[:10]
    return bool(value) if kind == "checkbox" else str(value or "")


def read_applications(database_id=None):
    """Every tracker row as {"id", "company", "role", "stage", "source", "applied_on", "referral"}. A row without an
    applied date takes the day it was created. Raises TrackerError when Notion refuses or a property is missing."""
    database_id = database_id or TRACKER_DB_ID
    headers, rows, cursor = notion_headers(), [], None
    for _ in range(MAX_PAGES):
        res = notion_post(f"databases/{database_id}/query",
                          {"page_size": 100, **({"start_cursor": cursor} if cursor else {})}, headers)
        if res.status_code != 200:
            hint = {401: "check NOTION_TOKEN", 404: "share the tracker with your integration (database ··· menu > "
                                                    "Connections)"}.get(res.status_code, (res.text or "")[:200])
            raise TrackerError(f"Notion answered HTTP {res.status_code} for the tracker: {hint}")
        data = res.json()
        for page in data.get("results") or []:
            props = page.get("properties") or {}
            if missing := [f"{PROPERTIES[k]!r} (outcomes.properties.{k})" for k in ("company", "stage")
                           if PROPERTIES[k] not in props]:
                raise TrackerError(f"the tracker has no property {' or '.join(missing)}")
            row = {k: _value(props.get(name)) for k, name in PROPERTIES.items()}
            rows.append({**row, "id": page["id"], "referral": row["referral"] is True,
                         "applied_on": row["applied_on"] or (page.get("created_time") or "")[:10]})
        cursor = data.get("next_cursor")
        if not data.get("has_more") or not cursor:
            break
    return [r for r in rows if r["company"]]


def load_stages():
    """{row id: {"company", "role", "stage", "on"}}: the furthest interview stage each application was seen at."""
    raw = load_state(STAGES_PATH, {})
    return raw if isinstance(raw, dict) else {}


def furthest_stage(application, stages):
    """The furthest interview stage `application` is at now or was seen at before, or ''."""
    reached = [s for s in (application["stage"], (stages.get(application["id"]) or {}).get("stage")) if s in INTERVIEW_STAGES]
    return max(reached, key=INTERVIEW_STAGES.index, default="")


def remember_stages(applications, today=None):
    """Note each application's interview stage when it is further than any noted before; returns how many changed."""
    today = today or datetime.now(UTC).date().isoformat()
    changed = 0
    with state_lock():
        stages = load_stages()
        for a in applications:
            stage = furthest_stage(a, stages)
            if stage and stage != (stages.get(a["id"]) or {}).get("stage"):
                stages[a["id"]] = {"company": a["company"], "role": a["role"][:100], "stage": stage, "on": today}
                changed += 1
        if changed:
            atomic_write_json(STAGES_PATH, stages, indent=1)
    return changed


def outcome(application, stages, today):
    """INTERVIEW, REJECTED, NO_REPLY or WAITING, or None for a row that says nothing (not sent yet, withdrawn)."""
    stage = application["stage"]
    if furthest_stage(application, stages):
        return INTERVIEW
    if stage in IGNORED_STAGES:
        return None
    if stage in REJECTED_STAGES:
        return REJECTED
    waited = days_open(application["applied_on"], today)
    return NO_REPLY if stage in NO_REPLY_STAGES or (waited or 0) >= NO_REPLY_DAYS else WAITING
