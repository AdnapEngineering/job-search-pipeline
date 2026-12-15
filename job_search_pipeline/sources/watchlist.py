"""Company watchlist: read chosen companies' own job boards directly, for those the ATS feed misses or lists late.

`job-search watch URL` (commands/watch.py) adds a board to data/watchlist.json. Every fetch then lists all open roles
on each one through the ATS's public API (Ashby, Greenhouse, Lever; on Workday, the roles its search finds for
sources.search_terms) and puts them through the same Stage 1 filters as the feed. A role counts as first seen when it first shows up here, not when it was published, so roles already open
when a company is added get looked at too; `posted` keeps the published date.
"""
import logging
import os
import re
import time
from collections import Counter
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta
from urllib.parse import quote, unquote

from job_search_pipeline.core.config import CFG, atomic_write_json, get_path, load_state
from job_search_pipeline.core.http import get_json, log_failure, post_json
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
# A Workday career site, {tenant}.wd{N}.myworkdayjobs.com/[{locale}/]{site}, or its API path /wday/cxs/{tenant}/{site}.
# Its slug is "host/site". A two-letter site ("us") is not taken for a locale: "job" can't be a site.
_WORKDAY_RE = re.compile(
    r"([a-z0-9-]+\.wd\d+\.myworkdayjobs\.com)/(?:wday/cxs/[a-z0-9_-]+/|[a-z]{2}(?:-[a-z]{2})?/)?"
    r"(?!(?:job|details|wday)(?:[/?#\"'\s<>]|$))([a-z0-9_-]+)", re.IGNORECASE)
ATS_NAMES = {"ashby": "Ashby", "greenhouse": "Greenhouse", "lever": "Lever", "lever_eu": "Lever", "workday": "Workday"}


def find_boards(text):
    """Every distinct (ats, slug) whose job board is linked or embedded in `text` (a URL or a page's HTML)."""
    found = {}
    for ats, pattern in _BOARD_RES:
        for slug in pattern.findall(text or ""):
            slug = unquote(slug)
            if slug.lower() not in _NOT_SLUGS:
                found.setdefault((ats, slug.lower()), (ats, slug))
    for host, site in _WORKDAY_RE.findall(text or ""):
        slug = f"{host.lower()}/{site}"
        found.setdefault(("workday", slug.lower()), ("workday", slug))
    return list(found.values())


def load_watchlist():
    raw = load_state(WATCHLIST_PATH, [])
    return [e for e in raw if isinstance(e, dict) and e.get("ats") in ATS_NAMES and e.get("slug")] \
        if isinstance(raw, list) else []


def board_name(ats, slug):
    """The part of a board's slug that names the company: a Workday slug is "{tenant}.wd5.myworkdayjobs.com/{site}"."""
    return slug.split(".")[0] if ats == "workday" else slug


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
             "posted": j.get("first_published"), "company": j.get("company_name"),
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


# Workday's search returns at most 20 roles a request. A large company's site has thousands, so it is searched for each
# of sources.search_terms, up to WORKDAY_PAGES_PER_TERM pages, with a pause between requests, instead of read whole.
WORKDAY_PAGE = 20
WORKDAY_PAGES_PER_TERM = 2
WORKDAY_PAUSE_SECONDS = 0.5
_WORKDAY_POSTED_RE = re.compile(r"posted (today|yesterday|(\d+) days? ago)", re.IGNORECASE)


def _workday_posted(text):
    """The day a Workday search result was posted ("Posted 3 Days Ago"), or None ("Posted 30+ Days Ago" is vague)."""
    m = _WORKDAY_POSTED_RE.search(text or "")
    if not m:
        return None
    days = 0 if m.group(1).lower() == "today" else 1 if m.group(1).lower() == "yesterday" else int(m.group(2))
    return (datetime.now(UTC) - timedelta(days=days)).date().isoformat()


def _workday_jobs(slug):
    """Roles on a Workday career site that its search finds for sources.search_terms. The results carry no description:
    Stage 2 reads each from the posting's own API, along with the places of a role listed as "2 Locations"."""
    host, _, site = slug.partition("/")
    api = f"https://{host}/wday/cxs/{host.split('.')[0]}/{site}/jobs"
    roles = {}
    for term in dict.fromkeys(CFG["sources"]["search_terms"] or [""]):
        total = 0
        for page in range(WORKDAY_PAGES_PER_TERM):
            if roles or page:
                time.sleep(WORKDAY_PAUSE_SECONDS)
            data = post_json(api, {"appliedFacets": {}, "limit": WORKDAY_PAGE, "offset": page * WORKDAY_PAGE,
                                   "searchText": term})
            postings = data.get("jobPostings") or []
            total = total or int(data.get("total") or 0)  # later pages may say 0
            for p in postings:
                path = p.get("externalPath")
                if path and path not in roles:
                    roles[path] = {"id": path, "title": p.get("title"), "url": f"https://{host}/{site}{path}",
                                   "posted": _workday_posted(p.get("postedOn")), "location": p.get("locationsText") or "",
                                   "remote": False, "description": ""}
            if len(postings) < WORKDAY_PAGE or (page + 1) * WORKDAY_PAGE >= total:
                break
    return list(roles.values())


def board_jobs(ats, slug):
    """Every open role on a board (on Workday, the ones its search finds for your search terms); raises when it can't
    be read."""
    if ats == "ashby":
        return _ashby_jobs(slug)
    if ats == "greenhouse":
        return _greenhouse_jobs(slug)
    if ats == "workday":
        return _workday_jobs(slug)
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
