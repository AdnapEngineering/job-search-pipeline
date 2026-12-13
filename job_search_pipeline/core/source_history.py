"""Per-run source history (`data/source_history.json`) and the report `job-search sources` prints.

`source_stats.json` holds only the last fetch. Each run that fetches also appends one entry here: per source, the
rows it returned and kept, whether it was blocked or cooling down, and how many of this run's open matches came
from it, reached the score bar, or got an APPLY verdict. The report adds those up over the last runs and points
out sources that cost run time without results.
"""
import os
from collections.abc import Iterable
from typing import Any

from job_search_pipeline.core.config import atomic_write_json, get_path, load_json
from job_search_pipeline.core.locks import state_lock
from job_search_pipeline.core.types import Job
from job_search_pipeline.core.urls import normalize_url

# Next to source_stats.json, like the delivery ledger beside the blocklist: no new paths key to configure
HISTORY_PATH = os.path.join(os.path.dirname(get_path("source_stats")), "source_history.json")
KEEP_RUNS = 90

SOURCE_LABELS = [
    ("github_feed", "GitHub feed"),
    ("watchlist", "Watchlist"),
    ("linkedin", "LinkedIn"),
    ("indeed", "Indeed"),
    ("glassdoor", "Glassdoor"),
    ("zip_recruiter", "ZipRecruiter"),
    ("google", "Google Jobs"),
    ("jobicy", "Jobicy"),
    ("himalayas", "Himalayas"),
    ("wwr", "WWR"),
    ("hn", "HN"),
    ("remoteok", "Remote OK"),
]
_LABEL = dict(SOURCE_LABELS)
# A posting's `ats` field for the sources that are not the ATS feed; any other value is an ATS (the feed)
_ATS_SOURCE = {
    "linkedin": "linkedin", "indeed": "indeed", "glassdoor": "glassdoor", "ziprecruiter": "zip_recruiter",
    "google jobs": "google", "remoteok": "remoteok", "jobicy": "jobicy", "himalayas": "himalayas",
    "we work remotely": "wwr", "hn who's hiring": "hn", "watchlist": "watchlist",
}


_LEGEND = ("Rows: returned by the source (the GitHub feed: rows that passed its filters). Kept: passed the Stage 1 "
           "filters. Matches: open matches it brought (after the blocklist); APPLY: AI verdict. Blocked / Cooling: "
           "runs it was rate-limited, or skipped while cooling down.")


def source_of(ats: str | None) -> str:
    return _ATS_SOURCE.get(str(ats or "").strip().lower(), "github_feed")


def run_entry(stats: dict[str, Any], matches: list[Job], ai_skipped: list[Job], enriched: list[Job], min_score: int,
              now: str) -> dict[str, Any]:
    """One history entry from the last fetch's stats and this run's matches (attributed via the postings' `ats`)."""
    ats_by_url = {normalize_url(j["url"]): j.get("via") or j.get("ats") for j in enriched if isinstance(j, dict) and j.get("url")}
    sources: dict[str, dict[str, Any]] = {}
    for key, _ in SOURCE_LABELS:
        s = stats.get(key)
        if not isinstance(s, dict):
            continue
        # The feed's `fetched` is its whole archive; what it kept is what it brought this run
        rec = {"rows": s.get("kept", 0) if key == "github_feed" else s.get("raw", s.get("kept", 0)),
               "kept": s.get("kept", 0), "matches": 0, "at_bar": 0, "apply": 0}
        if s.get("rate_limited"):
            rec["blocked"] = True
        if s.get("cooldown_queries") is not None:
            rec["cooling"] = True
        if s.get("error"):
            rec["error"] = True
        sources[key] = rec

    def bucket(job: Job) -> dict[str, Any]:
        key = source_of(ats_by_url.get(normalize_url(job.get("url") or "")))
        return sources.setdefault(key, {"rows": 0, "kept": 0, "matches": 0, "at_bar": 0, "apply": 0})

    for job in matches:
        rec = bucket(job)
        rec["matches"] += 1
        if job.get("score", 0) >= min_score and not job.get("review_failed"):
            rec["at_bar"] += 1
        if job.get("verdict") == "apply":
            rec["apply"] += 1
    for job in ai_skipped:
        rec = bucket(job)
        rec["ai_skipped"] = rec.get("ai_skipped", 0) + 1
    return {"time": now, "min_score": min_score, "sources": sources}


def load() -> list[dict[str, Any]]:
    history = load_json(HISTORY_PATH, default=[])
    return history if isinstance(history, list) else []


def record(entry: dict[str, Any]) -> None:
    with state_lock():
        history = [*load(), entry][-KEEP_RUNS:]
        atomic_write_json(HISTORY_PATH, history, indent=1)


def report(history: list[dict[str, Any]], runs: int = 14) -> str:
    """The report text for the last `runs` entries."""
    recent = [e for e in history if isinstance(e, dict)][-runs:]
    if not recent:
        return ("No source history yet. Each run that fetches postings adds an entry "
                f"({HISTORY_PATH}); run the pipeline, then try again.")
    first, last = str(recent[0].get("time", ""))[:10], str(recent[-1].get("time", ""))[:10]
    bars = sorted({bar for e in recent if (bar := e.get("min_score")) is not None})
    cols = ["Source", "Runs", "Rows", "Kept", "Matches", f"At {bars[0]}%+" if len(bars) == 1 else "At bar",
            "APPLY", "Blocked", "Cooling"]
    rows, hints = [], []
    keys = [k for k, _ in SOURCE_LABELS] + sorted({k for e in recent for k in e.get("sources", {})} - set(_LABEL))
    for key in keys:
        seen = [e["sources"][key] for e in recent if isinstance(e.get("sources", {}).get(key), dict)]
        if not seen:
            continue
        label = _LABEL.get(key, key)
        total = {f: sum(s.get(f, 0) for s in seen) for f in ("rows", "kept", "matches", "at_bar", "apply")}
        blocked = sum(1 for s in seen if s.get("blocked"))
        cooling = sum(1 for s in seen if s.get("cooling"))
        rows.append([label, len(seen), total["rows"], total["kept"], total["matches"], total["at_bar"], total["apply"],
                     blocked, cooling])
        ran = [s for s in seen if not s.get("cooling")]
        if len(ran) >= 3 and not any(s.get("rows") for s in ran):
            hints.append(f"{label} returned no rows in all {len(ran)} runs it ran"
                         + (f" (blocked in {blocked})" if blocked else "")
                         + ": remove it from your sources, or find out why (`job-search --check`, the run log).")
        if cooling >= max(2, (len(seen) + 1) // 2):
            hints.append(f"{label} was cooling down after a block in {cooling} of {len(seen)} runs: it rarely gets "
                         "through, so consider removing it from sources.searches.")
        if len(ran) >= 5 and total["kept"] and not total["matches"]:
            hints.append(f"{label} brought {total['kept']} rows in {len(ran)} runs but no matches: it costs run "
                         "time without results for this search.")
    widths = [max(len(str(r[i])) for r in [cols, *rows]) for i in range(len(cols))]

    def fmt(row: Iterable[object]) -> str:
        return "  ".join(str(v).ljust(w) if i == 0 else str(v).rjust(w) for i, (v, w) in enumerate(zip(row, widths, strict=True)))

    lines = [f"Sources over the last {len(recent)} runs ({first} to {last})", "", fmt(cols), *map(fmt, rows), "",
             _LEGEND]
    if hints:
        lines += ["", "Worth a look:", *(f"- {h}" for h in hints)]
    return "\n".join(lines)
