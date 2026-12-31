"""Ask again, before the AI review, whether each match is still open.

Stage 2 fetches a description once and keeps it, so a posting that closed afterwards would stay an open match until it
left the fetch window, up to 30 days later. Here every match is looked up where its description comes from (scrape.py):
the ATS's API, or the posting's own page.

Only a clear answer counts. A role whose board or page can't be read stays, and so does one on a job board (Indeed,
Glassdoor), which can't be asked. A closed role is marked expired in enriched_jobs.json, along with its job-board
copies, so Stage 3 drops it from then on.
"""
import asyncio
import logging
from datetime import UTC, datetime, timedelta

import aiohttp

from job_search_pipeline.core.blocklist import role_key
from job_search_pipeline.core.config import atomic_write_json, load_json
from job_search_pipeline.core.descriptions import EXPIRED, OK, failed
from job_search_pipeline.core.http import log_failure, public_socket
from job_search_pipeline.core.urls import (
    is_aggregator_url,
    is_web_url,
    normalize_url,
)
from job_search_pipeline.evaluate import drop_funnel, record_drop
from job_search_pipeline.scrape import SCRAPE_CONCURRENCY, fetch_jd

log = logging.getLogger("job_search_pipeline.open_check")

RECHECK_AFTER = timedelta(hours=12)  # a posting read more recently, by Stage 2 or here, isn't asked about again


def _due(row, now):
    """True when the saved row's posting was last read more than RECHECK_AFTER ago, or at an unknown time."""
    try:
        return now - datetime.fromisoformat(row["jd_checked"]) > RECHECK_AFTER
    except (KeyError, TypeError, ValueError):
        return True


async def _ask(jobs, session=None):
    """The Description each job's posting has now, in order."""
    semaphore = asyncio.Semaphore(SCRAPE_CONCURRENCY)

    async def one(job, session):
        async with semaphore:
            try:
                return await fetch_jd(session, job)
            except Exception as e:  # a lookup failure must never cost a match
                log_failure(log, f"Could not check whether {job.get('url')} is still open", e)
                return failed(type(e).__name__)

    if session is not None:
        return await asyncio.gather(*(one(job, session) for job in jobs))
    connector = aiohttp.TCPConnector(limit=50, limit_per_host=10, ttl_dns_cache=300, socket_factory=public_socket)
    async with aiohttp.ClientSession(connector=connector) as own:
        return await asyncio.gather(*(one(job, own) for job in jobs))


def drop_closed(eval_results, enriched_path, session=None, now=None):
    """Take the matches whose posting has closed out of eval_results["top_matches"]. Returns how many were asked about."""
    now = now or datetime.now(UTC)
    saved = load_json(enriched_path, default=[])
    rows = {normalize_url(row["url"]): row for row in saved if row.get("url")} if isinstance(saved, list) else {}
    matches = eval_results["top_matches"]
    asked = [j for j in matches if is_web_url(j.get("url")) and not is_aggregator_url(j["url"])
             and _due(rows.get(normalize_url(j["url"])) or {}, now)]
    if not asked:
        return 0

    drops = {d["rule"]: d for d in eval_results.get("dropped_by_rule") or []}
    closed, copies = [], {}
    for job, desc in zip(asked, asyncio.run(_ask(asked, session)), strict=True):
        row = rows.get(normalize_url(job["url"]))
        if row is not None and desc.status in (OK, EXPIRED):
            row["jd_checked"] = now.isoformat(timespec="seconds")
        if desc.status != EXPIRED:
            continue
        closed.append(job)
        record_drop(drops, job, {"rejected_by": "expired", "detail": desc.detail})
        if row is not None:
            row.update(jd_status=EXPIRED, jd_detail=desc.detail)
        copies.update(dict.fromkeys([role_key(job.get("company"), job.get("title")), *job.get("dup_keys", [])], desc.detail))
    copies.pop("", None)
    for row in rows.values():  # a job board keeps its copy up after the employer has closed the role
        if is_aggregator_url(row["url"]) and (detail := copies.get(role_key(row.get("company"), row.get("title")))):
            row.update(jd_status=EXPIRED, jd_detail=detail)

    if rows:
        atomic_write_json(enriched_path, saved)
    if closed:
        eval_results["top_matches"] = [j for j in matches if not any(j is c for c in closed)]
        eval_results["dropped_by_rule"] = drop_funnel(drops)
        print(f"Dropped {len(closed)} match(es) that have closed since they were found:")
        for job in closed:
            print(f"  {job.get('company')} - {job.get('title')}: {job['url']}")
    return len(asked)
