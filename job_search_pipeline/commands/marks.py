"""`job-search dismiss URL ...` and `job-search applied URL ...`: stop roles coming back, from the command line.

Both blocklist each role's URL and its role keys (company|title and description key, found in the digest's match
store or the fetched postings), so the role and its reposts are skipped by every later run and every output.
`applied` also records the company as applied to, so a later role there is tagged. `--undo` reverses either.
`dismiss` also saves the role as turned down, with `--reason` if given, for `job-search outcomes`.
The digest's match store records the choice, so the HTML page shows it in every browser after the next run.
"""
import argparse
import sys

from job_search_pipeline.core import passed_over
from job_search_pipeline.core.blocklist import (
    append_to_blocklist,
    append_to_role_blocklist,
    forget_applied_companies,
    job_keys,
    record_applied_companies,
    remove_from_blocklist,
    remove_from_role_blocklist,
)
from job_search_pipeline.core.config import atomic_write_json, get_path, load_json
from job_search_pipeline.core.locks import state_lock
from job_search_pipeline.core.urls import normalize_url
from job_search_pipeline.outputs.html_digest import DIGEST_STORE_PATH

ENRICHED_JOBS = get_path("enriched_jobs")
STATUS = {"dismiss": "dismissed", "applied": "applied"}


def parse_args(argv):
    action = argv[0] if argv else "dismiss"
    parser = argparse.ArgumentParser(
        prog=f"job-search {action}",
        description=("Mark roles applied: blocklist them and remember the company." if action == "applied" else
                     "Dismiss roles: blocklist their URL and role keys so they and their reposts never come back."))
    parser.add_argument("urls", nargs="+", metavar="URL", help="Posting URL(s), as shown in the digest or Notion")
    parser.add_argument("--undo", action="store_true", help="Reverse an earlier dismiss / applied for these URLs")
    if action == "dismiss":
        parser.add_argument("--reason", default="", metavar="TEXT",
                            help="Why these roles didn't fit; `job-search outcomes` lists the latest reasons")
    args = parser.parse_args(argv[1:])
    if args.undo and getattr(args, "reason", ""):
        parser.error("--reason can't be combined with --undo")
    return action, args


def find_role(url, store, enriched):
    """(store key or None, the role's record) for a URL: its match-store record (also under a repost's old URL),
    else the fetched posting; (None, {}) when neither knows it."""
    key = normalize_url(url)
    if isinstance(store.get(key), dict):
        return key, store[key]
    for k, rec in store.items():
        if isinstance(rec, dict) and key in {normalize_url(u) for u in rec.get("previous_urls") or []}:
            return k, rec
    for job in enriched:
        if isinstance(job, dict) and job.get("url") and normalize_url(job["url"]) == key:
            return None, job
    return None, {}


def _role_keys(role):
    return set(role.get("keys") or []) | job_keys(role)


def main(argv):
    try:
        action, args = parse_args(argv)
    except SystemExit as e:  # argparse already printed the usage
        return 2 if e.code else 0
    bad = [u for u in args.urls if not u.lower().startswith(("http://", "https://"))]
    if bad:
        print(f"Not a posting URL: {', '.join(bad)}", file=sys.stderr)
        return 2
    store = load_json(DIGEST_STORE_PATH, default={})
    store = store if isinstance(store, dict) else {}
    enriched = load_json(ENRICHED_JOBS, default=[])
    enriched = enriched if isinstance(enriched, list) else []

    urls, keys, companies, store_keys, turned_down = set(), set(), set(), set(), []
    for url in args.urls:
        store_key, role = find_role(url, store, enriched)
        urls |= {normalize_url(url), *([role["url"]] if role.get("url") else []), *(role.get("previous_urls") or [])}
        keys |= _role_keys(role)
        if role.get("company"):
            companies.add(role["company"])
        if store_key:
            store_keys.add(store_key)
        if action == "dismiss" and (role or args.reason):
            turned_down.append({"company": role.get("company") or "", "title": role.get("title") or "",
                                "url": role.get("url") or url, "score": role.get("score"), "reason": args.reason.strip(),
                                "found": (role.get("first_seen") or "")[:10]})
        label = f"{role.get('company') or 'Unknown'} · {role.get('title') or 'Unknown role'}" if role else url
        verb = "Undone" if args.undo else ("Applied" if action == "applied" else "Dismissed")
        print(f"{verb}: {label}")
        if not role:
            print("  Note: not among recent matches, so only this exact URL is "
                  + ("unblocked." if args.undo else "blocked; a repost under another link can still show up."))

    if args.undo:
        remove_from_blocklist(urls)
        remove_from_role_blocklist(keys)
        passed_over.forget(urls)
        if action == "applied":
            forget_applied_companies(companies)
    else:
        append_to_blocklist(sorted(urls))
        append_to_role_blocklist(keys)
        passed_over.remember(turned_down)
        if action == "applied":
            record_applied_companies(sorted(companies))
    _record_status(store_keys, None if args.undo else STATUS[action])
    return 0


def _record_status(store_keys, status):
    """Save the choice on the roles' match-store records, which the digest page reads."""
    if not store_keys:
        return
    with state_lock():
        store = load_json(DIGEST_STORE_PATH, default={})
        if not isinstance(store, dict):
            return
        for k in store_keys:
            if isinstance(store.get(k), dict):
                if status:
                    store[k]["status"] = status
                else:
                    store[k].pop("status", None)
        atomic_write_json(DIGEST_STORE_PATH, store, indent=1)
