"""Every role an output wrote, with what was known about it at the time (`data/synced_roles.jsonl`).

The fetch files forget a role within days and rows get deleted from Notion, so without this nothing is left to say
which kinds of role led anywhere. One JSON object per line, added once per role. `job-search outcomes` joins it with
what became of the applications.
"""
import json
import logging
import os
from collections.abc import Iterable, Mapping
from typing import Any

from job_search_pipeline.core.config import get_path
from job_search_pipeline.core.locks import state_lock
from job_search_pipeline.core.source_history import source_of
from job_search_pipeline.core.types import Job
from job_search_pipeline.core.urls import normalize_url

log = logging.getLogger("job_search_pipeline.core.synced_roles")

# Next to source_stats.json, like the source history: no new paths key to configure
SYNCED_ROLES_PATH = os.path.join(os.path.dirname(get_path("source_stats")), "synced_roles.jsonl")

_FIELDS = ("url", "board_url", "company", "title", "location", "score", "keyword_score", "verdict", "components",
           "blockers", "priority", "posted", "first_seen", "third_party", "applied_company")


def load() -> list[dict[str, Any]]:
    """Every recorded role, oldest first. A line that can't be read (a run killed while writing) is left out."""
    if not os.path.exists(SYNCED_ROLES_PATH):
        return []
    roles, bad = [], 0
    with open(SYNCED_ROLES_PATH, encoding="utf-8") as f:
        for line in f:
            try:
                role = json.loads(line) if line.strip() else None
            except ValueError:
                role, bad = None, bad + 1
            if isinstance(role, dict):
                roles.append(role)
    if bad:
        log.warning(f"Left out {bad} unreadable line(s) in {SYNCED_ROLES_PATH}")
    return roles


def append(roles: Iterable[Mapping[str, Any]]) -> int:
    """Add the roles whose URL is not recorded yet; returns how many that was."""
    with state_lock():
        known = {normalize_url(r.get("url") or "") for r in load()}
        lines = []
        for role in roles:
            key = normalize_url(role.get("url") or "")
            if key and key not in known:
                known.add(key)
                lines.append(json.dumps(role, ensure_ascii=False) + "\n")
        if lines:
            with open(SYNCED_ROLES_PATH, "a+", encoding="utf-8") as f:
                f.seek(0, os.SEEK_END)
                if f.tell():  # a line cut short must not swallow the next one
                    f.seek(f.tell() - 1)
                    if f.read(1) != "\n":
                        f.write("\n")
                f.writelines(lines)
    return len(lines)


def record(matches: Iterable[Job], outputs: Mapping[str, Iterable[str]], enriched: Iterable[Job], now: str,
           scoring: str = "") -> int:
    """Record each match that one of `outputs` ({name: URLs written this run}) took. `scoring` identifies the rubric
    behind its Match %, since a score only compares with others from the same one. Returns how many roles were new."""
    written: dict[str, list[str]] = {}
    for name, urls in outputs.items():
        for url in urls:
            written.setdefault(normalize_url(url), []).append(name)
    fetched = {normalize_url(j["url"]): j for j in enriched if isinstance(j, dict) and j.get("url")}
    roles = []
    for job in matches:
        if not (names := written.get(normalize_url(job.get("url") or ""))):
            continue
        # A role re-pointed at the employer's posting was fetched under the job board's link
        row = fetched.get(normalize_url(job.get("board_url") or "")) or fetched.get(normalize_url(job["url"])) or {}
        roles.append({"synced_at": now, "outputs": names,
                      **{k: job.get(k) for k in _FIELDS if job.get(k) not in (None, "", [])},
                      "source": source_of(row.get("via") or row.get("ats")), "scoring": scoring,
                      "description": row.get("description_full") or ""})
    return append(roles)
