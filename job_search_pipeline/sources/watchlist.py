"""Company watchlist: read chosen companies' own job boards directly, for those the ATS feed misses or lists late.

`job-search watch URL` (commands/watch.py) adds a board to data/watchlist.json. Every fetch then lists all open roles
on each one through the ATS's public API (Ashby, Greenhouse, Lever) and puts them through the same Stage 1 filters as
the feed. A role counts as first seen when it first shows up here, not when it was published, so roles already open
when a company is added get looked at too; `posted` keeps the published date.
"""
import logging
import os
import re
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from urllib.parse import quote, unquote

from job_search_pipeline.core.config import atomic_write_json, get_path, load_state
from job_search_pipeline.core.http import get_json, log_failure
from job_search_pipeline.core.locks import state_lock
from job_search_pipeline.scrape import (
    clean_html,
    extract_requirements,
    lever_description,
    workplace_note,
)
from job_search_pipeline.sources.filter import filter_reason

log = logging.getLogger("job_search_pipeline.sources.watchlist")

# Next to the other state files, like source_history.json: no new paths key to configure
WATCHLIST_PATH = os.path.join(os.path.dirname(get_path("source_stats")), "watchlist.json")
CONCURRENCY = 4

_SLUG = r"([^/?&#\"'\\\s<>]+)"
# Public board links, embed scripts and API URLs all name the board the same way
_BOARD_RES = [
    ("ashby", re.compile(r"(?:jobs|api)\.ashbyhq\.com/(?:posting-api/job-board/)?" + _SLUG, re.IGNORECASE)),
    ("greenhouse", re.compile(r"(?:job-)?boards(?:-api)?(?:\.eu)?\.greenhouse\.io/(?:v1/boards/|embed/job_(?:board|app)(?:/js)?\?(?:[^\"'\s<>]*&)?for=)?" + _SLUG,
                              re.IGNORECASE)),
    ("lever_eu", re.compile(r"eu\.lever\.co/(?:v0/postings/)?" + _SLUG, re.IGNORECASE)),
    ("lever", re.compile(r"(?:jobs|api)\.lever\.co/(?:v0/postings/)?" + _SLUG, re.IGNORECASE)),
]
_NOT_SLUGS = {"embed", "api", "v0", "v1", "posting-api", "assets", "static", "favicon.ico", "robots.txt"}
ATS_NAMES = {"ashby": "Ashby", "greenhouse": "Greenhouse", "lever": "Lever", "lever_eu": "Lever"}


def find_boards(text):
    """Every distinct (ats, slug) whose job board is linked or embedded in `text` (a URL or a page's HTML)."""
    found = {}
    for ats, pattern in _BOARD_RES:
        for slug in pattern.findall(text or ""):
            slug = unquote(slug)
            if slug.lower() not in _NOT_SLUGS:
                found.setdefault((ats, slug.lower()), (ats, slug))
    return list(found.values())


def load_watchlist():
    raw = load_state(WATCHLIST_PATH, [])
    return [e for e in raw if isinstance(e, dict) and e.get("ats") in ATS_NAMES and e.get("slug")] \
        if isinstance(raw, list) else []


def save_watchlist(entries):
    atomic_write_json(WATCHLIST_PATH, entries, indent=1)


def entry_key(entry):
    return entry["ats"], entry["slug"].lower()


def _ashby_jobs(slug):
    jobs = []
    for j in get_json(f"https://api.ashbyhq.com/posting-api/job-board/{quote(slug)}").get("jobs") or []:
        if j.get("isListed") is False:
            continue
        places = [j.get("location"), *[p.get("location") for p in j.get("secondaryLocations") or []]]
        # isRemote is also true on hybrid roles, so workplaceType decides when it is set
        workplace = (j.get("workplaceType") or "").lower()
        jobs.append({"id": j["id"], "title": j.get("title"), "url": j.get("jobUrl"), "posted": j.get("publishedAt"),
                     "location": "; ".join(p.strip() for p in places if p),
                     "remote": workplace == "remote" if workplace else j.get("isRemote") is True, "workplace": workplace,
                     "description": j.get("descriptionHtml") or j.get("descriptionPlain") or ""})
    return jobs


def _greenhouse_jobs(slug):
    return [{"id": str(j["id"]), "title": j.get("title"), "url": j.get("absolute_url"),
             "posted": j.get("first_published") or j.get("updated_at"), "company": j.get("company_name"),
             "location": (j.get("location") or {}).get("name") or "", "remote": False,
             "description": j.get("content") or ""}
            for j in get_json(f"https://boards-api.greenhouse.io/v1/boards/{quote(slug)}/jobs?content=true").get("jobs") or []]


def _lever_jobs(slug, host="api.lever.co"):
    jobs = []
    for j in get_json(f"https://{host}/v0/postings/{quote(slug)}?mode=json"):
        cats = j.get("categories") or {}
        created = j.get("createdAt")
        jobs.append({"id": j["id"], "title": j.get("text"), "url": j.get("hostedUrl"),
                     "posted": datetime.fromtimestamp(created / 1000, UTC).isoformat() if created else None,
                     "location": "; ".join(cats.get("allLocations") or [cats.get("location") or ""]),
                     "remote": (j.get("workplaceType") or "").lower() == "remote", "workplace": j.get("workplaceType"),
                     "description": lever_description(j)})
    return jobs


def board_jobs(ats, slug):
    """Every open role on a board; raises when it can't be read."""
    if ats == "ashby":
        return _ashby_jobs(slug)
    if ats == "greenhouse":
        return _greenhouse_jobs(slug)
    return _lever_jobs(slug, "api.eu.lever.co" if ats == "lever_eu" else "api.lever.co")


def to_job(role, entry, first_seen):
    """A board role in the shape the feed's rows have. The boards' list calls already return the description, so
    Stage 2 has nothing to fetch; `via` credits the role to the watchlist in the source history."""
    desc = clean_html(role["description"])
    if desc:
        desc += workplace_note(role.get("workplace"))
    return {"title": role["title"] or "", "company": entry["name"], "location": role["location"],
            "remote": role["remote"], "url": role["url"], "ats": ATS_NAMES[entry["ats"]], "salary": None,
            "first_seen": first_seen, "posted": (role["posted"] or "")[:10] or None, "via": "watchlist",
            **({"description_full": desc, "description_ai": extract_requirements(desc)} if desc else {})}


def _read_board(entry):
    try:
        return board_jobs(entry["ats"], entry["slug"]), ""
    except Exception as e:  # one unreadable board must not cost the others
        log_failure(log, f"Watchlist: could not read {entry['name']}", e)
        return None, f"{type(e).__name__}: {e}"[:80]


def fetch_watchlist(stats=None):
    """Roles on the watched boards that pass the Stage 1 filters. Counts, drop reasons and failures go into stats."""
    entries = load_watchlist()
    if not entries:
        return []
    with ThreadPoolExecutor(CONCURRENCY) as pool:
        results = {entry_key(e): r for e, r in zip(entries, pool.map(_read_board, entries), strict=True)}

    now = datetime.now(UTC).isoformat(timespec="seconds")
    kept, dropped, failed, raw = [], Counter(), [], 0
    with state_lock():
        current = load_watchlist()  # again: `job-search watch` may have changed it meanwhile
        for entry in current:
            roles, error = results.get(entry_key(entry), (None, ""))
            if roles is None:
                if error:
                    failed.append(entry["name"])
                continue
            seen = entry.get("seen") or {}
            entry["seen"] = {r["id"]: seen.get(r["id"]) or now for r in roles}  # closed roles drop out
            raw += len(roles)
            for role in roles:
                job = to_job(role, entry, entry["seen"][role["id"]])
                if reason := filter_reason(job):
                    dropped[reason] += 1
                else:
                    kept.append(job)
        save_watchlist(current)
    print(f"  Watchlist: {len(kept)} of {raw} open roles at {len(entries)} companies passed filters")
    if stats is not None:
        stats["watchlist"] = {"raw": raw, "kept": len(kept), "dropped": dict(dropped.most_common())}
        if failed:
            stats["watchlist"]["error"] = f"{len(failed)} of {len(entries)} boards: {', '.join(failed)}"[:120]
    return kept
