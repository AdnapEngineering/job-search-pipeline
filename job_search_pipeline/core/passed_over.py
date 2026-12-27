"""Roles the person turned down, with their reason (`data/not_a_match.json`).

They come from whichever output the person uses: a Notion row or an Obsidian note ticked as not a match, or
`job-search dismiss`. Rows and notes get deleted once handled, and the reason with them. `job-search outcomes` shows
these beside the roles that were applied to. Nothing here changes a score or drops a role.
"""
import os
import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

from job_search_pipeline.core.config import atomic_write_json, get_path, load_state
from job_search_pipeline.core.locks import state_lock
from job_search_pipeline.core.urls import normalize_url

# Next to source_stats.json, like the synced roles: no new paths key to configure
PASSED_OVER_PATH = os.path.join(os.path.dirname(get_path("source_stats")), "not_a_match.json")


def score_of(text: Any) -> int | None:
    """The Match % at the start of a hand-editable field ("92%", "92", "92% (by hand)"), or None."""
    m = re.match(r"\s*(\d{1,3})(?!\d)", str(text if text is not None else ""))
    return int(m.group(1)) if m else None


def load() -> dict[str, dict[str, Any]]:
    """{posting URL, or the row's own name when it has none: {"company", "title", "url", "score", "reason", "found", "on"}}."""
    raw = load_state(PASSED_OVER_PATH, {})
    return raw if isinstance(raw, dict) else {}


def remember(rows: Iterable[Mapping[str, Any]], today: str = "") -> int:
    """Save the turned-down `rows`; returns how many are new or have a new reason. A role is kept once, by its URL,
    whichever outputs it was turned down in. A row without one goes by its "id". A reason is often written or changed
    after the tick, so the latest one counts, but one that was cleared is kept."""
    today = today or datetime.now(UTC).date().isoformat()
    changed = 0
    with state_lock():
        saved = load()
        for row in rows:
            key = normalize_url(row.get("url") or "") or row.get("id")
            old = saved.get(key or "")
            if not key or (old and row["reason"] in ("", old.get("reason"))):
                continue
            saved[key] = {**{k: v for k, v in row.items() if k != "id"}, "on": (old or {}).get("on") or today}
            changed += 1
        if changed:
            atomic_write_json(PASSED_OVER_PATH, saved, indent=1)
    return changed


def forget(urls: Iterable[str]) -> None:
    """Drop the roles at `urls`, for `job-search dismiss --undo`."""
    with state_lock():
        saved = load()
        kept = {k: v for k, v in saved.items() if k not in {normalize_url(u) for u in urls}}
        if len(kept) < len(saved):
            atomic_write_json(PASSED_OVER_PATH, kept, indent=1)
