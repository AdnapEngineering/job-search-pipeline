"""Plain-text alternative to Notion: append each run's new qualified matches to a .txt log.

Useful for piping results into another documentation platform (Obsidian, Confluence,
a wiki, a spreadsheet import, ...) without a Notion account.
"""
import contextlib
import os
from datetime import datetime

from job_search_pipeline.core.blocklist import (
    BLOCKLIST_PATH,
    applied_note,
    display_company,
    record_delivered,
    select_new_matches,
    tag_applied,
)
from job_search_pipeline.core.config import CFG, atomic_write_json, get_path, load_json

TEXT_EXPORT_ENABLED = bool(CFG["text_export"]["enabled"])
TEXT_EXPORT_PATH = get_path("text_export")


def format_job(job: dict) -> str:
    """One match as a headline plus indented detail lines (empty fields are omitted)."""
    lines = [f"[{job.get('score', 0)}%] {display_company(job.get('company'))} — {job.get('title') or 'Unknown Role'}"]
    details = (
        ("Location", job.get("location")),
        ("Posted", job.get("posted")),
        ("Why", " ".join(filter(None, [applied_note(job), job.get("reason")]))),
        ("Careers page", job.get("direct_link_note")),
        ("Link", job.get("url")),
    )
    lines.extend(f"    {label}: {value}" for label, value in details if value)
    lines.extend(f"    Also open: {e['title']} ({e['score']}%) {e['url']}" for e in job.get("also_open") or [])
    return "\n".join(lines)


SINK = "txt"
# URLs a run is about to append, kept until they are recorded as delivered. Only a run stopped in between leaves any,
# which tells its roles apart from ones exported earlier and since let back in (`dismiss --undo`).
PENDING_PATH = os.path.join(os.path.dirname(BLOCKLIST_PATH), "text_export_pending.json")


def _load_pending() -> set[str]:
    raw = load_json(PENDING_PATH, default=[])  # damaged: at worst a role is written twice
    return {u for u in raw if isinstance(u, str)} if isinstance(raw, list) else set()


def _save_pending(urls: set[str]) -> None:
    if urls:
        atomic_write_json(PENDING_PATH, sorted(urls), indent=1)
    else:
        with contextlib.suppress(FileNotFoundError):
            os.remove(PENDING_PATH)


def _written_lines(path) -> set[str]:
    try:
        # The person may have saved it in another encoding; only the ASCII "Link:" lines matter here
        with open(path, encoding="utf-8", errors="replace") as f:
            return set(f.read().splitlines())
    except FileNotFoundError:
        return set()


def export_jobs_to_text(jobs, path=TEXT_EXPORT_PATH, min_score=75, active_sinks=()):
    """Append new qualified jobs (score >= min_score, not blocklisted) to `path`; returns the exported URLs.

    Exported roles are recorded so later runs only append new ones; with other `active_sinks` (this run's
    outputs) a role is blocklisted once they have it too, and is not appended again meanwhile.
    """
    new_jobs = select_new_matches(jobs, min_score, verbose=False, sink=SINK)
    if not new_jobs:
        print(f"No new matches to export to {path}.")
        return []

    # A run stopped between writing and recording leaves roles here that were never blocklisted: record, don't repeat
    pending = _load_pending()
    written = _written_lines(path) if pending else set()
    to_write = [j for j in new_jobs if j["url"] not in pending or f"    Link: {j['url']}" not in written]
    header = (f"===== Job Search Run {datetime.now():%Y-%m-%d %H:%M} — "
              f"{len(to_write)} new match(es) (min score {min_score}%) =====")
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    if to_write:
        _save_pending(pending | {j["url"] for j in to_write})
        with open(path, "a", encoding="utf-8") as f:
            f.write(header + "\n\n" + "\n\n".join(format_job(j) for j in tag_applied(to_write)) + "\n\n")

    record_delivered(new_jobs, SINK, active_sinks)
    _save_pending(pending - {j["url"] for j in new_jobs})
    print(f"Exported {len(to_write)} new match(es) to {path}.")
    return [j["url"] for j in new_jobs]
