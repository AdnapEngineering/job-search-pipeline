"""Stage 5: sync qualified matches to a Notion database and maintain the run-summary Callout block."""
import json
import logging
import os
import re
import sys
import time
from datetime import UTC, datetime, timedelta

import requests

from job_search_pipeline.core import passed_over
from job_search_pipeline.core.blocklist import (
    BLOCKLIST_PATH,
    also_open_text,
    applied_note,
    display_company,
    job_keys,
    record_applied_companies,
    record_delivered,
    select_new_matches,
    tag_applied,
)
from job_search_pipeline.core.config import (
    CFG,
    CONFIG_PATH,
    atomic_write_json,
    get_path,
    load_json,
    load_state,
)
from job_search_pipeline.core.errors import OutputFailed
from job_search_pipeline.core.http import log_failure
from job_search_pipeline.core.locks import state_lock
from job_search_pipeline.core.log import setup_logging
from job_search_pipeline.core.urls import normalize_url
from job_search_pipeline.outputs.markdown import skip_reason

log = logging.getLogger("job_search_pipeline.outputs.notion")

_NOTION_CFG = CFG["notion"]

NOTION_API = "https://api.notion.com/v1"
NOTION_VERSION = _NOTION_CFG["notion_version"]
DEFAULT_DB_ID = os.environ.get("NOTION_DATABASE_ID") or _NOTION_CFG.get("database_id") or ""
RUN_HISTORY_PATH = get_path("run_history")
# Properties the Job Prospects database must have (name -> Notion type); "Originally Posted" is optional
NOTION_PROPERTIES = {
    "Company & Stage": "title",
    "Role Title & Compensation": "rich_text",
    "Location": "rich_text",
    "Why It Matches": "rich_text",
    "Match %": "rich_text",
    "Link": "url",
    "Date Posted": "date",
}
OPTIONAL_NOTION_PROPERTIES = {"Originally Posted": "date"}
REQUEST_TIMEOUT = 15
SYNC_DELAY_SECONDS = 0.35  # stays under Notion's ~3 requests/second rate limit
RICH_TEXT_MAX = 2000  # Notion's limit for one rich-text segment
RUN_HISTORY_KEEP = 10
RATE_LIMIT_RETRIES = 3
RATE_LIMIT_MAX_WAIT = 30  # seconds; caps a Retry-After header
PENDING_PATH = os.path.join(os.path.dirname(BLOCKLIST_PATH), "notion_pending.json")
PENDING_MAX_DAYS = 7  # then the page is created without a lookup, so a stuck entry can't hide a job forever

session = requests.Session()
session.mount("https://", requests.adapters.HTTPAdapter(
    pool_connections=4,
    pool_maxsize=8,
    max_retries=requests.adapters.Retry(total=3, backoff_factor=0.5, status_forcelist=[429, 500, 502, 503])
))


def get_notion_token() -> str:
    """Bearer token from the environment (NOTION_TOKEN / NOTION_API_KEY) or config.json."""
    token = (os.environ.get("NOTION_TOKEN") or os.environ.get("NOTION_API_KEY")
             or _NOTION_CFG.get("notion_token"))
    if not token:
        raise RuntimeError(f"Missing NOTION_TOKEN in environment or at {CONFIG_PATH}")
    return token if token.startswith("Bearer ") else f"Bearer {token}"


def notion_headers() -> dict:
    return {
        "Authorization": get_notion_token(),
        "Notion-Version": NOTION_VERSION,
        "Content-Type": "application/json",
    }


def _rich_text(content: str) -> dict:
    return {"rich_text": [{"text": {"content": content}}]}


def _build_notion_payload(job: dict, database_id: str, optional: bool = True) -> dict:
    """Build the Notion page-create payload from a job dict. `optional=False` leaves out the
    OPTIONAL_NOTION_PROPERTIES, for a database that doesn't have them."""
    first_seen = job.get("first_seen")
    date_str = first_seen[:10] if first_seen else datetime.now(UTC).strftime("%Y-%m-%d")
    why = " ".join(filter(None, [applied_note(job),
                                 job.get("reason") or "Matches target criteria", also_open_text(job),
                                 job.get("direct_link_note")]))

    properties = {
        "Company & Stage": {"title": [{"text": {"content": display_company(job.get("company"))}}]},
        "Role Title & Compensation": _rich_text(job.get("title") or "Unknown Role"),
        "Location": _rich_text(job.get("location") or "Remote"),
        "Why It Matches": _rich_text(why[:RICH_TEXT_MAX]),
        "Match %": _rich_text(f"{job.get('score', 0)}%"),
        "Link": {"url": job.get("url", "")},
        "Date Posted": {"date": {"start": date_str}},
    }
    if optional and job.get("posted"):
        properties["Originally Posted"] = {"date": {"start": job["posted"][:10]}}
    return {"parent": {"database_id": database_id}, "properties": properties}


def _retry_after_seconds(res, attempt):
    try:
        wait = float(res.headers.get("Retry-After", ""))
    except (TypeError, ValueError):
        wait = 2 ** attempt
    return max(0.0, min(wait, RATE_LIMIT_MAX_WAIT))


def notion_post(path, payload, headers):
    """POST to the API, waiting out HTTP 429. The session's own retries skip POST (not idempotent), but a
    rate-limited request was never processed, so repeating it cannot create a duplicate page."""
    for attempt in range(RATE_LIMIT_RETRIES + 1):
        res = session.post(f"{NOTION_API}/{path}", headers=headers, json=payload, timeout=REQUEST_TIMEOUT)
        if res.status_code != 429 or attempt == RATE_LIMIT_RETRIES:
            return res
        wait = _retry_after_seconds(res, attempt)
        log.warning(f"Notion rate limit (429); retrying in {wait:.0f}s ({attempt + 1}/{RATE_LIMIT_RETRIES}).")
        time.sleep(wait)
    return res


def _create_page(payload, headers):
    return notion_post("pages", payload, headers)


def _find_page_by_link(url, database_id, headers):
    """True when the database has a page whose Link is `url`, False when it has none, None when Notion
    gave no usable answer."""
    body = {"filter": {"property": "Link", "url": {"equals": url}}, "page_size": 1}
    try:
        res = notion_post(f"databases/{database_id}/query", body, headers)
        data = res.json() if res.status_code == 200 else None
    except (requests.RequestException, ValueError):
        return None
    results = data.get("results") if isinstance(data, dict) else None
    return bool(results) if isinstance(results, list) else None


# What record_delivered needs to blocklist a job later exactly as it was sent
_PENDING_FIELDS = ("url", "company", "title", "jd_key", "dup_keys", "board_url", "also_open")


def load_pending() -> dict:
    """{canonical URL: {"since": ISO time, "job": {...}}} for pages Notion may have created without
    confirming it (see _remember_pending)."""
    raw = load_state(PENDING_PATH, {})
    return raw if isinstance(raw, dict) else {}


def _remember_pending(job):
    """Note that creating `job`'s page ended without an answer, so the page may or may not exist."""
    with state_lock():
        pending = load_pending()
        pending[normalize_url(job["url"])] = {
            "since": datetime.now(UTC).isoformat(timespec="seconds"),
            "job": {k: job[k] for k in _PENDING_FIELDS if job.get(k)},
        }
        atomic_write_json(PENDING_PATH, pending, indent=1)


def _forget_pending(key):
    with state_lock():
        pending = load_pending()
        if pending.pop(key, None) is not None:
            atomic_write_json(PENDING_PATH, pending, indent=1)


def _pending_entry_is_live(entry, now):
    """False for an entry older than PENDING_MAX_DAYS, or one too damaged to look up."""
    try:
        return bool(entry["job"]["url"]) and now - datetime.fromisoformat(entry["since"]) <= timedelta(days=PENDING_MAX_DAYS)
    except (KeyError, TypeError, ValueError):
        return False


def _prune_pending() -> dict:
    """The ledger without its expired and damaged entries, which are also dropped from the file."""
    with state_lock():
        pending = load_pending()
        now = datetime.now(UTC)
        live = {key: entry for key, entry in pending.items() if _pending_entry_is_live(entry, now)}
        if len(live) != len(pending):
            atomic_write_json(PENDING_PATH, live, indent=1)
    return live


def _pending_key(job, pending):
    """The ledger key of `job`'s unconfirmed page, or None. A repost matches by role key, as in the blocklist:
    its URL can differ from the one sent (a direct link replacing the job board's)."""
    url = normalize_url(job["url"])
    if url in pending:
        return url
    keys = job_keys(job)
    return next((key for key, entry in pending.items() if keys & job_keys(entry["job"])), None)


APPLIED_PROPERTY = "Applied"
NOT_A_MATCH_PROPERTY = "Not a Match"
MISMATCH_REASON_PROPERTY = "Mismatch Reason"
# Optional columns the person fills in and the sync only reads
READ_PROPERTIES = {APPLIED_PROPERTY: "checkbox", NOT_A_MATCH_PROPERTY: "checkbox", MISMATCH_REASON_PROPERTY: "rich_text"}
TICKED_QUERY_PAGES = 20  # 100 rows a page


def database_schema() -> dict:
    """The `properties` of a new Job Prospects database (what `job-search notion-setup` creates), built from
    the names the sync writes and reads, so the two cannot drift apart."""
    kinds = {**NOTION_PROPERTIES, **OPTIONAL_NOTION_PROPERTIES, **READ_PROPERTIES}
    return {name: {kind: {}} for name, kind in kinds.items()}


def _ticked_pages(database_id, checkbox, headers):
    """The database's pages with `checkbox` ticked. A database without that checkbox (Notion answers 400) gives none;
    an error part way keeps the pages read so far."""
    pages, cursor = [], None
    try:
        for _ in range(TICKED_QUERY_PAGES):
            body = {"filter": {"property": checkbox, "checkbox": {"equals": True}}, "page_size": 100,
                    **({"start_cursor": cursor} if cursor else {})}
            res = notion_post(f"databases/{database_id}/query", body, headers)
            if res.status_code != 200:
                break
            data = res.json()
            pages += data.get("results") or []
            cursor = data.get("next_cursor")
            if not data.get("has_more") or not cursor:
                break
    except (requests.RequestException, ValueError) as e:
        log.warning(f"Could not read every {checkbox} row from Notion: {e}")
    return pages


def _page_text(page, name):
    """The text of a page's title or text property, or ''."""
    prop = (page.get("properties") or {}).get(name) or {}
    parts = prop.get("title") or prop.get("rich_text") or []
    return "".join(t.get("plain_text") or (t.get("text") or {}).get("content") or "" for t in parts).strip()


def harvest_applied_companies(database_id, headers):
    """Record the companies of rows ticked in the database's optional "Applied" checkbox, so a later role at
    one of them is tagged even after its row is deleted. Returns how many companies were new."""
    names = [_page_text(page, "Company & Stage") for page in _ticked_pages(database_id, APPLIED_PROPERTY, headers)]
    names = [n for n in names if n]
    return record_applied_companies(names) if names else 0


def harvest_not_a_match(database_id, headers):
    """Save the rows ticked in the database's optional "Not a Match" checkbox and their "Mismatch Reason", so both
    outlive the row. Returns how many were new or have a new reason. Only a report reads them, so a problem here is
    logged and never costs the sync."""
    try:
        rows = []
        for page in _ticked_pages(database_id, NOT_A_MATCH_PROPERTY, headers):
            props = page.get("properties") or {}
            score = re.match(r"\s*(\d{1,3})\s*%", _page_text(page, "Match %"))
            rows.append({"id": page["id"], "company": _page_text(page, "Company & Stage"),
                         "title": _page_text(page, "Role Title & Compensation"),
                         "url": (props.get("Link") or {}).get("url") or "",
                         "score": int(score.group(1)) if score else None,
                         "reason": _page_text(page, MISMATCH_REASON_PROPERTY),
                         "found": (((props.get("Date Posted") or {}).get("date") or {}).get("start") or "")[:10]})
        return passed_over.remember(rows) if rows else 0
    except Exception as e:
        log_failure(log, "Could not save the Not a Match rows", e)
        return 0


SINK = "notion"


def _http_problem(res):
    """The reply's status ("HTTP 503"), with what to check when Notion refuses the integration itself."""
    hint = {401: "check NOTION_TOKEN", 403: "check the integration's permissions",
            404: "check that the page is shared with the integration"}.get(res.status_code)
    return f"HTTP {res.status_code}" + (f", {hint}" if hint else "")


def _raise_if_refused(res, what):
    """OutputFailed when Notion refuses the integration: every later run would fail the same way until it is fixed."""
    if res.status_code in (401, 403, 404):
        raise OutputFailed(f"could not {what} ({_http_problem(res)})")


def _missing_optional_property(res):
    """True when Notion refused a page because the database lacks one of the OPTIONAL_NOTION_PROPERTIES."""
    return res.status_code == 400 and any(name in (res.text or "") for name in OPTIONAL_NOTION_PROPERTIES)


def sync_jobs_to_notion(evaluated_jobs, database_id=DEFAULT_DB_ID, min_score=75, active_sinks=()):
    """Create a Notion page for each qualified job (score >= min_score); returns the URLs now in Notion.
    Each page is recorded as soon as it exists, so an interrupted run cannot create it again; with other
    `active_sinks` (this run's outputs) it is blocklisted once they have it too.

    A job whose last attempt ended without an answer is first looked up by its Link. If the page is there, it
    is recorded and its URL returned as well; if the lookup fails, the job waits for the next run.

    Raises OutputFailed when Notion confirmed none of the qualified jobs."""
    if not database_id:
        log.warning("Skipping Notion sync: no Notion database_id configured.")
        return []
    headers = notion_headers()

    # Even with nothing to sync: a row ticked today may be deleted before the next run that has something
    if harvest_applied_companies(database_id, headers):
        print("Recorded the companies of newly ticked Applied rows.")
    if noted := harvest_not_a_match(database_id, headers):
        print(f"Saved {noted} Not a Match row(s) and their reasons.")
    candidates = select_new_matches(evaluated_jobs, min_score, sink=SINK)
    print(f"Found {len(candidates)} jobs eligible for Notion sync (Score >= {min_score}%, not blocked).")
    if not candidates:
        return []
    candidates = tag_applied(candidates)

    created, confirmed = [], []
    total = len(candidates)
    pending = _prune_pending()
    problem = ""  # why the last job that didn't reach Notion didn't
    optional = True  # dropped for the rest of the run once the database turns out not to have them

    for idx, job in enumerate(candidates, 1):
        company = display_company(job.get("company"))
        title = job.get("title") or "Unknown Role"
        prefix = f"[{idx}/{total}]"
        if key := _pending_key(job, pending):
            sent = pending[key]["job"]
            found = _find_page_by_link(sent["url"], database_id, headers)
            time.sleep(SYNC_DELAY_SECONDS)
            if found is None:
                log.warning(f"{prefix} Could not check whether {company} is already in Notion; trying again next run.")
                problem = "a page left unconfirmed by an earlier run could not be looked up"
                continue
            if found:
                confirmed.append(job)
                record_delivered([sent], SINK, active_sinks)  # as it was sent, so its held-back roles go with it
                _forget_pending(key)
                print(f"{prefix} Already in Notion: {company} - {title}")
                continue
            _forget_pending(key)
        try:
            res = _create_page(_build_notion_payload(job, database_id, optional), headers)
            if optional and _missing_optional_property(res):
                optional = False
                log.warning(f"Notion database has no {', '.join(OPTIONAL_NOTION_PROPERTIES)} property; "
                            "syncing without it.")
                res = _create_page(_build_notion_payload(job, database_id, optional), headers)
            if res.status_code in (200, 201):
                created.append(job)
                record_delivered([job], SINK, active_sinks)
                print(f"{prefix} Synced: {company} - {title} ({job.get('score', 0)}%)")
            elif res.status_code == 400:
                log.warning(f"{prefix} Bad payload for {company}: {res.text}")
                problem = "HTTP 400, a payload Notion does not accept"
            else:
                problem = _http_problem(res)
                if res.status_code >= 500:  # unlike a 4xx, the page may have been created before the error
                    _remember_pending(job)
                log.warning(f"{prefix} Failed to sync {company} ({res.status_code}): {res.text}")
        except requests.Timeout:
            _remember_pending(job)
            log.warning(f"{prefix} Timeout syncing {company}; skipping.")
            problem = "no reply from Notion"
        except requests.RequestException as e:  # dropped connection or a reply cut short
            _remember_pending(job)
            log.warning(f"{prefix} Request error on {company}: {e}")
            problem = type(e).__name__

        time.sleep(SYNC_DELAY_SECONDS)

    print(f"Notion sync complete: {len(created)}/{total} jobs successfully created."
          + (f" {len(confirmed)} more confirmed from an earlier run." if confirmed else ""))
    if not created and not confirmed:
        raise OutputFailed(f"none of the {total} role(s) was confirmed in Notion; the last problem: {problem}")
    return [job["url"] for job in created + confirmed]


def match_tally(top_matches, min_score):
    """Counts behind the run summary. top_matches holds every open match the AI did not skip (50%+ by
    default), so the number at or above the sync threshold is reported separately from the total."""
    held = sum(1 for j in top_matches if j.get("review_failed"))
    at_threshold = sum(1 for j in top_matches if j.get("score", 0) >= min_score and not j.get("review_failed"))
    return {"at_threshold": at_threshold, "held": held,
            "third_party": sum(1 for j in top_matches if j.get("third_party"))}


def truncate_text(text, max_len=120):
    text = (text or "").strip().replace("\n", " ")
    return (text[:max_len] + "...") if len(text) > max_len else text


def _save_run_history(history):
    try:
        atomic_write_json(RUN_HISTORY_PATH, history[-RUN_HISTORY_KEEP:], indent=4)
    except OSError as e:
        log.warning(f"Error saving run history: {e}")


def _text(content: str, **annotations) -> dict:
    """One Notion rich-text segment, with annotations (bold, color, ...) only when given."""
    segment = {"type": "text", "text": {"content": content}}
    if annotations:
        segment["annotations"] = annotations
    return segment


def _role_line(entry: dict, suffix: str) -> list[dict]:
    """'• Company — Title' (linked when the entry has an http URL) followed by `suffix`."""
    url = entry.get("url", "")
    link = {"url": url} if url and url.startswith("http") else None
    company = display_company(entry.get("company"))
    label = _text(f"{company} — {entry.get('title') or 'Role'}", bold=True, underline=bool(link))
    label["text"]["link"] = link
    return [_text("• "), label, _text(suffix)]


def _build_summary_rich_text(eval_results, synced_urls, min_score=65, history=None):
    top_matches = eval_results.get("top_matches", [])
    manual_reviews = eval_results.get("manual_reviews", [])
    ai_skipped = eval_results.get("ai_skipped", [])
    location_filtered = eval_results.get("location_filtered", [])
    total_eval = eval_results.get("total_evaluated", len(top_matches) + len(manual_reviews) + len(ai_skipped))
    tally = match_tally(top_matches, min_score)

    now_str = datetime.now().strftime("%Y-%m-%d %H:%M:%S")
    rich_text = [_text(f"📋 Job Search Run Summary — {now_str}\n", bold=True)]

    counts = [
        ("Evaluated: ", total_eval, {}),
        ("  |  Open matches: ", len(top_matches), {}),
        (f"  |  At {min_score}%+: ", tally["at_threshold"], {}),
        ("  |  Synced: ", len(synced_urls), {}),
        ("  |  Held (AI review failed): ", tally["held"], {"color": "orange" if tally["held"] else "default"}),
        ("  |  Manual Reviews: ", len(manual_reviews), {"color": "orange" if manual_reviews else "default"}),
        ("  |  AI Skipped: ", len(ai_skipped), {}),
        ("  |  Location/Onsite Dropped: ", len(location_filtered), {}),
    ]
    for i, (label, value, extra) in enumerate(counts):
        line_end = "\n" if i == len(counts) - 1 else ""
        rich_text.append(_text(label, color="gray"))
        rich_text.append(_text(f"{value}{line_end}", bold=True, **extra))

    health = eval_results.get("source_health")
    if health:
        rich_text.append(_text(f"{health['line']}\n", color="gray"))
        rich_text.extend(_text(f"⚠️ {w}\n", color="red") for w in health["warnings"])
    rich_text.append(_text("\n"))

    if manual_reviews:
        rich_text.append(_text(f"⚠️ Manual Reviews Required ({len(manual_reviews)} failed scrapes):\n",
                               bold=True, color="orange"))
        for mr in manual_reviews[:5]:
            reason = truncate_text(mr.get("reason", "Failed scrape / missing description"), 80)
            rich_text.extend(_role_line(mr, f" ({reason})\n"))
        rich_text.append(_text("\n"))

    if top_matches:
        shown = top_matches[:5]
        rich_text.append(_text(f"🎯 Open Matches, best first (showing {len(shown)} of {len(top_matches)}):\n", bold=True))
        for tm in shown:
            reason = truncate_text(tm.get("reason", ""), 85)
            rich_text.extend(_role_line(tm, f" ({tm.get('score', 0)}%) — {reason}\n"))
        rich_text.append(_text("\n"))

    if ai_skipped:
        shown = ai_skipped[:4]
        rich_text.append(_text(f"🚫 Filtered by AI Review ({len(ai_skipped)}):\n", bold=True, color="gray"))
        for sk in shown:
            company = display_company(sk.get("company"))
            why = truncate_text(skip_reason(sk), 110)
            rich_text.append(_text(f"• {company} ({sk.get('title') or 'Role'}): {why}\n", color="gray"))
        if len(ai_skipped) > len(shown):
            rich_text.append(_text(f"• ...and {len(ai_skipped) - len(shown)} more filtered roles\n",
                                   color="gray", italic=True))

    if history:
        rich_text.append(_text("\n🕒 Recent Runs:\n", bold=True, color="gray"))
        rich_text.extend(_text(f"• {h['time']}: {h['summary']}\n", color="gray") for h in history[-4:])

    return rich_text


def record_run(eval_results, synced_urls, min_score=80) -> list[dict]:
    """Append this run to the persisted history and return the previous runs (call once per run)."""
    top_matches = eval_results.get("top_matches", [])
    manual_reviews = eval_results.get("manual_reviews", [])
    ai_skipped = eval_results.get("ai_skipped", [])
    total_eval = eval_results.get("total_evaluated", len(top_matches) + len(manual_reviews) + len(ai_skipped))

    history = load_json(RUN_HISTORY_PATH, default=[])
    previous = list(history)
    history.append({
        "time": datetime.now().strftime("%Y-%m-%d %H:%M"),
        "summary": f"{total_eval} eval, {len(top_matches)} open matches "
                   f"({match_tally(top_matches, min_score)['at_threshold']} at {min_score}%+), "
                   f"{len(synced_urls)} synced, {len(manual_reviews)} reviews",
    })
    _save_run_history(history)
    return previous


def _summary_block_gone(res) -> bool:
    """True when Notion says the saved summary block no longer exists (deleted, or archived in the trash)."""
    return res.status_code == 404 or (res.status_code == 400 and "archived" in (res.text or "").lower())


def _update_summary_block(block_id, rich_text, headers) -> str:
    """'updated', 'gone' (the block was deleted, so a new one is needed) or 'failed' (a transient error:
    creating a new block then would leave the old one on the page as a stale duplicate). Raises OutputFailed when
    Notion refuses the integration."""
    try:
        res = session.patch(f"{NOTION_API}/blocks/{block_id}", headers=headers,
                             json={"callout": {"rich_text": rich_text}}, timeout=REQUEST_TIMEOUT)
        if res.status_code in (200, 201):
            print(f"[Notion Log] Run summary updated in Notion (block {block_id}).")
            return "updated"
        if _summary_block_gone(res):
            log.warning(f"[Notion Log] Summary block {block_id} no longer exists ({res.status_code}). Re-creating it...")
            return "gone"
        _raise_if_refused(res, "update the run summary")
        log.warning(f"[Notion Log] Could not update summary block {block_id} ({res.status_code}); "
                    "leaving it until the next run.")
    except requests.RequestException as e:
        log.warning(f"[Notion Log] Failed to update block {block_id}: {e}; leaving it until the next run.")
    return "failed"


def _database_parent_page(database_id, headers):
    try:
        res = session.get(f"{NOTION_API}/databases/{database_id}", headers=headers, timeout=REQUEST_TIMEOUT)
        if res.status_code == 200:
            return res.json().get("parent", {}).get("page_id")
        _raise_if_refused(res, "read the database for the run summary")
    except requests.RequestException as e:
        log.warning(f"[Notion Log] Could not fetch parent page for database {database_id}: {e}")
    return None


def _create_summary_block(parent_page_id, database_id, rich_text, headers):
    """Insert a new Callout right after the database on its parent page; returns the new block id or None."""
    payload = {
        "children": [{
            "object": "block",
            "type": "callout",
            "callout": {
                "rich_text": rich_text,
                "icon": {"type": "emoji", "emoji": "📋"},
                "color": "gray_background",
            },
        }],
        "after": database_id,
    }
    try:
        res = session.patch(f"{NOTION_API}/blocks/{parent_page_id}/children", headers=headers,
                             json=payload, timeout=REQUEST_TIMEOUT)
        if res.status_code in (200, 201):
            results = res.json().get("results", [])
            if results and results[0].get("id"):
                return results[0]["id"]
        _raise_if_refused(res, "create the run summary")
        log.warning(f"[Notion Log] Failed to create summary block ({res.status_code}): {res.text}")
    except requests.RequestException as e:
        log.warning(f"[Notion Log] Error creating summary block: {e}")
    return None


def _remember_summary_block(block_id):
    """Persist the new block id in config.json so later runs update it in place."""
    with state_lock():
        if os.path.exists(CONFIG_PATH) and load_json(CONFIG_PATH) is None:
            log.warning(f"[Notion Log] {CONFIG_PATH} is unreadable; not saving summary_block_id {block_id}.")
            return
        cfg = load_json(CONFIG_PATH, default={})
        cfg.setdefault("notion", {})["summary_block_id"] = block_id
        try:
            atomic_write_json(CONFIG_PATH, cfg)
        except OSError as e:
            log.warning(f"[Notion Log] Could not save summary_block_id to {CONFIG_PATH}: {e}")


def log_run_summary_to_notion(eval_results, synced_urls, min_score=65, history=None):
    """Creates or updates the Callout run summary block on the parent page of the Job Prospects DB.
    `history` is the previous runs from record_run; when None, this run is recorded here. Returns the block's id, or
    None after an error the next run may not meet; raises OutputFailed when Notion refuses the integration."""
    if not DEFAULT_DB_ID:
        return None
    headers = notion_headers()

    # Read config.json fresh rather than CFG: _remember_summary_block rewrites it between runs
    cfg = load_json(CONFIG_PATH, default={}) or {}
    notion_cfg = cfg.get("notion") or {}
    summary_block_id = notion_cfg.get("summary_block_id")

    previous_runs = record_run(eval_results, synced_urls, min_score) if history is None else history
    rich_text = _build_summary_rich_text(eval_results, synced_urls, min_score=min_score, history=previous_runs)

    if summary_block_id:
        outcome = _update_summary_block(summary_block_id, rich_text, headers)
        if outcome == "updated":
            return summary_block_id
        if outcome == "failed":
            return None

    parent_page_id = notion_cfg.get("summary_page_id") or _database_parent_page(DEFAULT_DB_ID, headers)
    if not parent_page_id:
        log.warning("[Notion Log] Unable to determine parent page for run summary.")
        return None

    new_block_id = _create_summary_block(parent_page_id, DEFAULT_DB_ID, rich_text, headers)
    if new_block_id:
        _remember_summary_block(new_block_id)
        print(f"[Notion Log] Run summary created in Notion (block {new_block_id}).")
    return new_block_id


if __name__ == "__main__":
    setup_logging()
    if len(sys.argv) < 2:
        print("Usage: python3 -m job_search_pipeline.outputs.notion <evaluated_jobs.json> [min_score]")
        sys.exit(1)

    with open(sys.argv[1], encoding="utf-8") as f:
        data = json.load(f)

    score_thresh = int(sys.argv[2]) if len(sys.argv) > 2 else 75
    jobs = data.get("top_matches", data) if isinstance(data, dict) else data
    try:
        created = sync_jobs_to_notion(jobs, min_score=score_thresh)
    except OutputFailed as e:
        sys.exit(f"Notion sync failed: {e}")
    if isinstance(data, dict):
        log_run_summary_to_notion(data, created, min_score=score_thresh)
