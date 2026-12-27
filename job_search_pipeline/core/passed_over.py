"""Roles the person ticked "Not a Match" in Notion, with their reason (`data/not_a_match.json`).

Rows get deleted from Notion once handled, and the reason with them. `job-search outcomes` shows these beside the roles
that were applied to. Nothing here changes a score or drops a role.
"""
import os
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from job_search_pipeline.core.config import atomic_write_json, get_path, load_state
from job_search_pipeline.core.locks import state_lock

# Next to source_stats.json, like the synced roles: no new paths key to configure
PASSED_OVER_PATH = os.path.join(os.path.dirname(get_path("source_stats")), "not_a_match.json")


def load() -> dict[str, dict[str, Any]]:
    """{Notion row id: {"company", "title", "url", "score", "reason", "found", "on"}}."""
    raw = load_state(PASSED_OVER_PATH, {})
    return raw if isinstance(raw, dict) else {}


def remember(rows: Iterable[Mapping[str, Any]], today: str = "") -> int:
    """Save the ticked `rows`, each with its "id"; returns how many are new or have a new reason. A reason is often
    written or changed after the tick, so the latest one counts, but one that was cleared is kept."""
    today = today or datetime.now(UTC).date().isoformat()
    changed = 0
    with state_lock():
        saved = load()
        for row in rows:
            old = saved.get(row["id"])
            if old and row["reason"] in ("", old.get("reason")):
                continue
            saved[row["id"]] = {**{k: v for k, v in row.items() if k != "id"}, "on": (old or {}).get("on") or today}
            changed += 1
        if changed:
            atomic_write_json(PASSED_OVER_PATH, saved, indent=1)
    return changed
